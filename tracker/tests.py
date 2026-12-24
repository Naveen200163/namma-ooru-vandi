"""Automated unit and async WebSocket tests for Namma Ooru Vandi."""

from __future__ import annotations

import io
import json
import math
import tempfile
import time
import zipfile
from datetime import datetime, time as dt_time, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from tracker.consumers import ROUTE_REGISTRY
from tracker.models import BusRoute, BusStop, LiveBusPing
from tracker.routing import websocket_urlpatterns
from tracker.utils import (
    IST,
    MIN_FALLBACK_SPEED_KMPH,
    OFFLINE_TIMEOUT_SECONDS,
    calculate_eta_minutes,
    compute_scheduled_estimate,
    find_next_stop,
    haversine_km,
    normalize_route_number,
)


class UtilsTests(TestCase):
    def test_normalize_route_number(self):
        self.assertEqual(normalize_route_number("  70v "), "70V")
        self.assertEqual(normalize_route_number("m70!@#"), "M70")
        self.assertEqual(normalize_route_number(""), "")

    def test_haversine_known_chennai_distance(self):
        # Chennai Central (13.0827, 80.2750) to Guindy (13.0067, 80.2206) ~ 10.3 km
        dist = haversine_km(13.0827, 80.2750, 13.0067, 80.2206)
        self.assertGreater(dist, 9.5)
        self.assertLess(dist, 11.2)
        self.assertAlmostEqual(haversine_km(13.0827, 80.2707, 13.0827, 80.2707), 0.0, places=6)

    def test_eta_uses_rolling_avg_and_safe_fallback(self):
        # 5 km at 30 km/h = 10.0 mins
        self.assertAlmostEqual(calculate_eta_minutes(5.0, 30.0), 10.0, places=1)
        # Standstill (0 km/h), None, NaN, inf all fall back to 15 km/h
        expected_fallback = round((3.0 / MIN_FALLBACK_SPEED_KMPH) * 60.0, 1)
        self.assertEqual(calculate_eta_minutes(3.0, 0.0), expected_fallback)
        self.assertEqual(calculate_eta_minutes(3.0, 0.4), expected_fallback)
        self.assertEqual(calculate_eta_minutes(3.0, None), expected_fallback)
        self.assertEqual(calculate_eta_minutes(3.0, float("nan")), expected_fallback)
        self.assertEqual(calculate_eta_minutes(3.0, float("inf")), expected_fallback)
        self.assertIsNone(calculate_eta_minutes(None, 25.0))
        self.assertIsNone(calculate_eta_minutes(float("nan"), 25.0))

    def test_find_next_stop_progression(self):
        stops = [
            {"name": "Koyambedu CMBT", "latitude": 13.0694, "longitude": 80.2059, "sequence_order": 1},
            {"name": "Ashok Pillar", "latitude": 13.0373, "longitude": 80.2123, "sequence_order": 2},
            {"name": "Guindy", "latitude": 13.0067, "longitude": 80.2206, "sequence_order": 3},
        ]

        # Empty stops
        stop, dist = find_next_stop(13.06, 80.20, [])
        self.assertIsNone(stop)
        self.assertIsNone(dist)

        # Within 80m of stop 1 -> advances to stop 2
        stop, dist = find_next_stop(13.0694, 80.2059, stops)
        self.assertEqual(stop["name"], "Ashok Pillar")
        self.assertGreater(dist, 3.0)

        # Between stop 2 and stop 3 heading south -> stop 3
        stop, dist = find_next_stop(13.0250, 80.2160, stops, heading=170.0)
        self.assertEqual(stop["name"], "Guindy")
        self.assertGreater(dist, 1.0)

        # Near final stop -> remains final stop
        stop, dist = find_next_stop(13.0070, 80.2205, stops)
        self.assertEqual(stop["name"], "Guindy")
        self.assertLess(dist, 0.2)


class HttpAndPwaEndpointTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.route = BusRoute.objects.create(
            route_number="70v",
            origin="Avadi",
            destination="Tambaram",
        )
        BusStop.objects.create(
            route=self.route,
            name="Koyambedu",
            latitude=13.0694,
            longitude=80.2059,
            sequence_order=1,
        )
        BusStop.objects.create(
            route=self.route,
            name="Guindy",
            latitude=13.0067,
            longitude=80.2206,
            sequence_order=2,
        )

    def test_route_number_normalized_on_save(self):
        self.assertEqual(self.route.route_number, "70V")

    def test_index_renders_core_elements(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn("Namma Ooru Vandi", html)
        self.assertIn("tile.openstreetmap.org", html)
        self.assertIn("invert(100%) hue-rotate(180deg) brightness(95%) contrast(90%)", html)
        self.assertIn("100dvh", html)
        self.assertIn("navigator.wakeLock", html)
        self.assertIn("beforeinstallprompt", html)
        import re
        inline_scripts = "\n".join(
            re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S)
        )
        code_only = re.sub(r"//.*", "", inline_scripts)
        self.assertIsNone(re.search(r"\balert\s*\(", code_only))

    def test_manifest_and_service_worker_endpoints(self):
        manifest_resp = self.client.get("/manifest.json")
        self.assertEqual(manifest_resp.status_code, 200)
        self.assertIn("application/manifest+json", manifest_resp["Content-Type"])
        manifest = manifest_resp.json()
        self.assertEqual(manifest["name"], "Namma Ooru Vandi")
        self.assertEqual(manifest["short_name"], "NammaVandi")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["theme_color"], "#020617")

        sw_resp = self.client.get("/sw.js")
        self.assertEqual(sw_resp.status_code, 200)
        self.assertIn("javascript", sw_resp["Content-Type"])
        self.assertEqual(sw_resp["Service-Worker-Allowed"], "/")

    def test_health_and_route_apis(self):
        health = self.client.get("/health/")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        routes = self.client.get("/api/routes/?q=70")
        self.assertEqual(routes.status_code, 200)
        self.assertEqual(routes.json()["routes"][0]["route_number"], "70V")

        info = self.client.get("/api/routes/70v/")
        self.assertEqual(info.status_code, 200)
        data = info.json()
        self.assertTrue(data["exists"])
        self.assertEqual(len(data["stops"]), 2)

        # New case-insensitive /api/route/<route_number>/ endpoint with scheduled estimate
        detail = self.client.get("/api/route/70v/")
        self.assertEqual(detail.status_code, 200)
        detail_data = detail.json()
        self.assertTrue(detail_data["exists"])
        self.assertEqual(detail_data["route_number"], "70V")
        self.assertIsNotNone(detail_data["scheduled_estimate"])
        self.assertEqual(detail_data["scheduled_estimate"]["badge_label"], "SCHEDULED EST.")
        self.assertEqual(len(detail_data["scheduled_estimate"]["stop_timeline"]), 2)

    def test_index_has_chips_timeline_and_dual_mode_badges(self):
        html = self.client.get("/").content.decode("utf-8")
        for code in ("70V", "21G", "M70", "27B", "570"):
            self.assertIn(f'data-route-chip="{code}"', html)
        self.assertIn("Stops &amp; Timeline", html)
        self.assertIn("LIVE GPS", html)
        self.assertIn("SCHEDULED EST.", html)
        self.assertIn("/api/route/", html)


class SeedAndTimetableTests(TestCase):
    def test_seed_routes_is_idempotent_and_loads_all_mtc_routes(self):
        out1 = StringIO()
        call_command("seed_routes", stdout=out1)
        expected_codes = {"70V", "21G", "M70", "27B", "18A", "570"}
        self.assertTrue(
            expected_codes.issubset(set(BusRoute.objects.values_list("route_number", flat=True)))
        )
        first_stop_total = BusStop.objects.count()
        self.assertGreaterEqual(first_stop_total, 60)

        # Running a second time must not duplicate routes or stops
        out2 = StringIO()
        call_command("seed_routes", stdout=out2)
        self.assertEqual(BusRoute.objects.count(), 6)
        self.assertEqual(BusStop.objects.count(), first_stop_total)

        # Verify /api/route/ case-insensitive lookup on seeded route
        resp = self.client.get("/api/route/m70/")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["route_number"], "M70")
        self.assertEqual(payload["origin"], "CMBT")
        self.assertEqual(payload["destination"], "Thiruvanmiyur")
        self.assertGreaterEqual(len(payload["stops"]), 10)
        self.assertEqual(payload["scheduled_estimate"]["mode"], "scheduled")

    def test_scheduled_estimate_in_service_and_off_hours(self):
        stops = [
            {"name": "CMBT", "latitude": 13.0694, "longitude": 80.2059, "sequence_order": 1},
            {"name": "Guindy", "latitude": 13.0067, "longitude": 80.2206, "sequence_order": 2},
            {"name": "Tambaram", "latitude": 12.9255, "longitude": 80.1180, "sequence_order": 3},
        ]

        # Mid-day active service (10:30 IST with 15 min frequency & 60 min duration)
        midday_ist = datetime(2026, 12, 25, 10, 30, tzinfo=IST)
        est = compute_scheduled_estimate(
            "70V",
            stops,
            first_bus_time=dt_time(5, 0),
            last_bus_time=dt_time(22, 30),
            frequency_mins=15,
            avg_trip_duration_mins=60,
            now_ist=midday_ist,
        )
        self.assertIsNotNone(est)
        self.assertTrue(est["in_service"])
        self.assertEqual(est["badge_label"], "SCHEDULED EST.")
        self.assertEqual(est["last_departure_time"], "10:30")
        self.assertEqual(est["next_departure_time"], "10:45")
        self.assertEqual(est["next_stop_name"], "Guindy")
        self.assertEqual(len(est["stop_timeline"]), 3)

        # Mid-trip active service (10:38 IST -> 8 min elapsed since 10:30 departure)
        midtrip_ist = datetime(2026, 12, 25, 10, 38, tzinfo=IST)
        mid_est = compute_scheduled_estimate(
            "70V",
            stops,
            first_bus_time=dt_time(5, 0),
            last_bus_time=dt_time(22, 30),
            frequency_mins=15,
            avg_trip_duration_mins=60,
            now_ist=midtrip_ist,
        )
        self.assertTrue(mid_est["in_service"])
        self.assertGreater(mid_est["progress_percent"], 10.0)
        self.assertLess(mid_est["latitude"], 13.0694)
        self.assertGreater(mid_est["latitude"], 12.9255)

        # Late night off-hours (02:00 IST)
        night_ist = datetime(2026, 12, 25, 2, 0, tzinfo=IST)
        off_est = compute_scheduled_estimate(
            "70V",
            stops,
            first_bus_time=dt_time(5, 0),
            last_bus_time=dt_time(22, 30),
            frequency_mins=15,
            avg_trip_duration_mins=60,
            now_ist=night_ist,
        )
        self.assertFalse(off_est["in_service"])
        self.assertEqual(off_est["next_departure_time"], "05:00")
        self.assertEqual(off_est["current_stop_name"], "CMBT")
        self.assertAlmostEqual(off_est["latitude"], 13.0694, places=4)


class BulkImportSearchAndAdminTests(TestCase):
    def setUp(self):
        self.client = Client()
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username="admin_tester",
            email="admin@example.com",
            password="test-password-123",
        )

    def test_import_gtfs_csv_and_clear_old(self):
        BusRoute.objects.create(route_number="OLD1", origin="A", destination="B", source="seed")

        csv_content = (
            "route_number,origin,destination,stop_name,latitude,longitude,sequence_order,frequency_mins\n"
            "11G,Broadway,Kalaignar Centenary,Broadway,13.0891,80.2862,1,10\n"
            "11G,Broadway,Kalaignar Centenary,Egmore,13.0732,80.2609,2,10\n"
            "47A,Besant Nagar,ICF,Besant Nagar,13.0002,80.2668,1,15\n"
            "47A,Besant Nagar,ICF,Adyar,13.0012,80.2565,2,15\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as tmp:
            tmp.write(csv_content)
            csv_path = tmp.name

        try:
            call_command("import_gtfs", csv_path, stdout=StringIO())
            self.assertTrue(BusRoute.objects.filter(route_number="OLD1").exists())
            self.assertTrue(BusRoute.objects.filter(route_number="11G", source="csv").exists())
            self.assertEqual(BusRoute.objects.get(route_number="11G").stops.count(), 2)
            self.assertEqual(BusRoute.objects.get(route_number="11G").frequency_mins, 10)

            # Re-import with --clear-old removes OLD1 atomically
            call_command("import_gtfs", csv_path, "--clear-old", stdout=StringIO())
            self.assertFalse(BusRoute.objects.filter(route_number="OLD1").exists())
            self.assertEqual(BusRoute.objects.count(), 2)
            self.assertEqual(BusStop.objects.count(), 4)
        finally:
            Path(csv_path).unlink(missing_ok=True)

    def test_import_gtfs_zip_archive(self):
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            zip_path = tmp.name

        try:
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(
                    "routes.txt",
                    "route_id,route_short_name,route_long_name\nR1,29C,Perambur - Besant Nagar\n",
                )
                zf.writestr(
                    "stops.txt",
                    "stop_id,stop_name,stop_lat,stop_lon\n"
                    "S1,Perambur,13.1120,80.2330\n"
                    "S2,Mylapore,13.0339,80.2676\n"
                    "S3,Besant Nagar,13.0002,80.2668\n",
                )
                zf.writestr(
                    "calendar.txt",
                    "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday\n"
                    "WK,1,1,1,1,1,1,1\n",
                )
                zf.writestr(
                    "trips.txt",
                    "route_id,service_id,trip_id,trip_headsign\n"
                    "R1,WK,T1,Besant Nagar\n"
                    "R1,WK,T2,Besant Nagar\n",
                )
                zf.writestr(
                    "stop_times.txt",
                    "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                    "T1,06:00:00,06:00:00,S1,1\n"
                    "T1,06:25:00,06:25:00,S2,2\n"
                    "T1,06:45:00,06:45:00,S3,3\n"
                    "T2,06:20:00,06:20:00,S1,1\n"
                    "T2,06:45:00,06:45:00,S2,2\n"
                    "T2,07:05:00,07:05:00,S3,3\n",
                )

            call_command("import_gtfs", zip_path, stdout=StringIO())
            route = BusRoute.objects.get(route_number="29C")
            self.assertEqual(route.source, "gtfs")
            self.assertTrue(route.is_verified)
            self.assertEqual(route.stops.count(), 3)
            self.assertEqual(route.origin, "Perambur")
            self.assertEqual(route.destination, "Besant Nagar")
            self.assertEqual(route.frequency_mins, 20)
            self.assertEqual(route.avg_trip_duration_mins, 45)
        finally:
            Path(zip_path).unlink(missing_ok=True)

    def test_fetch_osm_mtc_parses_overpass_and_handles_errors(self):
        fake_payload = {
            "elements": [
                {"type": "node", "id": 1, "lat": 13.0694, "lon": 80.2059, "tags": {"name": "CMBT"}},
                {"type": "node", "id": 2, "lat": 13.0067, "lon": 80.2206, "tags": {"name": "Guindy"}},
                {
                    "type": "relation",
                    "id": 99,
                    "tags": {"ref": "M70A", "network": "MTC", "from": "CMBT", "to": "Guindy"},
                    "members": [
                        {"type": "node", "ref": 1, "role": "stop"},
                        {"type": "node", "ref": 2, "role": "platform"},
                    ],
                },
            ]
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(fake_payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch("urllib.request.urlopen", return_value=mock_resp):
            call_command("fetch_osm_mtc", stdout=StringIO())

        route = BusRoute.objects.get(route_number="M70A")
        self.assertEqual(route.source, "osm")
        self.assertEqual(route.stops.count(), 2)

        with patch("urllib.request.urlopen", side_effect=OSError("timeout")):
            with self.assertRaises(CommandError):
                call_command("fetch_osm_mtc", stdout=StringIO())

    def test_autocomplete_search_ranks_prefix_before_substring(self):
        BusRoute.objects.create(route_number="70V", origin="CMBT", destination="Vandalur")
        BusRoute.objects.create(route_number="M70", origin="CMBT", destination="Thiruvanmiyur")
        BusRoute.objects.create(route_number="570", origin="CMBT", destination="Kelambakkam")
        BusRoute.objects.create(route_number="21G", origin="Broadway", destination="Tambaram")

        resp = self.client.get("/api/routes/search/?q=70")
        self.assertEqual(resp.status_code, 200)
        codes = [r["route_number"] for r in resp.json()["routes"]]
        self.assertEqual(codes[0], "70V")
        self.assertIn("M70", codes)
        self.assertIn("570", codes)
        self.assertNotIn("21G", codes)

    def test_unknown_route_auto_registers_as_community_route(self):
        self.assertFalse(BusRoute.objects.filter(route_number="11G").exists())

        resp = self.client.get("/api/route/11g/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["exists"])
        self.assertTrue(data["community_created"])
        self.assertFalse(data["is_verified"])
        self.assertFalse(data["has_timetable"])
        self.assertEqual(data["source"], "community")
        self.assertIn("Timetable not yet loaded for 11G", data["notice"])

        route = BusRoute.objects.get(route_number="11G")
        self.assertFalse(route.is_verified)
        self.assertEqual(route.source, "community")

    def test_admin_csv_upload_and_export_action(self):
        self.client.force_login(self.admin_user)
        import_url = reverse("admin:tracker_busroute_import")

        get_resp = self.client.get(import_url)
        self.assertEqual(get_resp.status_code, 200)

        csv_bytes = (
            "route_number,origin,destination,stop_name,latitude,longitude,sequence_order\n"
            "47A,Besant Nagar,ICF,Besant Nagar,13.0002,80.2668,1\n"
            "47A,Besant Nagar,ICF,ICF,13.0991,80.2194,2\n"
        ).encode("utf-8")
        upload = SimpleUploadedFile("mtc.csv", csv_bytes, content_type="text/csv")

        post_resp = self.client.post(import_url, {"data_file": upload}, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertTrue(BusRoute.objects.filter(route_number="47A", source="csv").exists())

        # Verify CSV export action
        route_47a = BusRoute.objects.get(route_number="47A")
        changelist_url = reverse("admin:tracker_busroute_changelist")
        export_resp = self.client.post(
            changelist_url,
            {"action": "export_routes_csv", "_selected_action": [str(route_47a.pk)]},
        )
        self.assertEqual(export_resp.status_code, 200)
        self.assertIn("text/csv", export_resp["Content-Type"])
        self.assertIn("47A,Besant Nagar,ICF", export_resp.content.decode("utf-8"))


class BusTrackingConsumerTests(TransactionTestCase):
    def setUp(self):
        ROUTE_REGISTRY.reset()
        self.app = URLRouter(websocket_urlpatterns)
        self.route = BusRoute.objects.create(
            route_number="21G",
            origin="Broadway",
            destination="Tambaram",
        )
        BusStop.objects.create(
            route=self.route,
            name="Saidapet",
            latitude=13.0213,
            longitude=80.2231,
            sequence_order=1,
        )
        BusStop.objects.create(
            route=self.route,
            name="Guindy",
            latitude=13.0067,
            longitude=80.2206,
            sequence_order=2,
        )

    def tearDown(self):
        ROUTE_REGISTRY.reset()

    async def test_validation_averaging_and_eta_broadcast(self):
        comm_a = WebsocketCommunicator(self.app, "/ws/bus/21g/")
        comm_b = WebsocketCommunicator(self.app, "/ws/bus/21G/")

        connected_a, _ = await comm_a.connect()
        connected_b, _ = await comm_b.connect()
        self.assertTrue(connected_a)
        self.assertTrue(connected_b)

        # Initial snapshot is waiting with 0 broadcasters
        init_a = await comm_a.receive_json_from()
        init_b = await comm_b.receive_json_from()
        self.assertEqual(init_a["status"], "waiting")
        self.assertEqual(init_b["active_broadcasters"], 0)

        # Reject weak GPS accuracy (> 150m)
        await comm_a.send_json_to(
            {
                "type": "gps_ping",
                "latitude": 13.0210,
                "longitude": 80.2230,
                "speed_kmph": 20.0,
                "accuracy_meters": 180.0,
            }
        )
        rejected_acc = await comm_a.receive_json_from()
        self.assertEqual(rejected_acc["type"], "gps_rejected")
        self.assertEqual(rejected_acc["code"], "LOW_ACCURACY")

        # Reject reported speed glitch (> 100 km/h)
        await comm_a.send_json_to(
            {
                "type": "gps_ping",
                "latitude": 13.0210,
                "longitude": 80.2230,
                "speed_kmph": 125.0,
                "accuracy_meters": 15.0,
            }
        )
        rejected_spd = await comm_a.receive_json_from()
        self.assertEqual(rejected_spd["type"], "gps_rejected")
        self.assertEqual(rejected_spd["code"], "SPEED_GLITCH")

        # Valid fix from passenger A
        await comm_a.send_json_to(
            {
                "type": "gps_ping",
                "latitude": 13.0212,
                "longitude": 80.2230,
                "speed_kmph": 24.0,
                "heading": 190.0,
                "accuracy_meters": 12.0,
            }
        )
        update_a1 = await comm_a.receive_json_from()
        update_b1 = await comm_b.receive_json_from()
        self.assertEqual(update_a1["status"], "live")
        self.assertEqual(update_b1["active_broadcasters"], 1)
        self.assertEqual(update_a1["next_stop_name"], "Guindy")
        self.assertIsNotNone(update_a1["distance_km"])
        self.assertIsNotNone(update_a1["eta_minutes"])
        self.assertTrue(math.isfinite(update_a1["eta_minutes"]))
        self.assertEqual(update_a1["live_speed_kmph"], 24.0)

        # Jump glitch from passenger A (~10 km in < 1 second => calculated speed >> 100 km/h)
        await comm_a.send_json_to(
            {
                "type": "gps_ping",
                "latitude": 13.1200,
                "longitude": 80.2230,
                "speed_kmph": 20.0,
                "accuracy_meters": 10.0,
            }
        )
        rejected_jump = await comm_a.receive_json_from()
        self.assertEqual(rejected_jump["type"], "gps_rejected")
        self.assertEqual(rejected_jump["code"], "SPEED_GLITCH")

        # Valid fix from passenger B on the same bus -> coordinates averaged!
        await comm_b.send_json_to(
            {
                "type": "gps_ping",
                "latitude": 13.0216,
                "longitude": 80.2234,
                "speed_kmph": 36.0,
                "heading": 190.0,
                "accuracy_meters": 16.0,
            }
        )
        update_a2 = await comm_a.receive_json_from()
        update_b2 = await comm_b.receive_json_from()
        self.assertEqual(update_a2["active_broadcasters"], 2)
        self.assertAlmostEqual(update_b2["latitude"], 13.0214, places=4)
        self.assertAlmostEqual(update_b2["longitude"], 80.2232, places=4)
        # Rolling average of 24.0 and (24+36)/2=30.0 -> 27.0
        self.assertAlmostEqual(update_a2["rolling_avg_speed_kmph"], 27.0, places=1)

        # Stop sharing decrements active_broadcasters
        await comm_a.send_json_to({"type": "stop_sharing"})
        msgs_a = [await comm_a.receive_json_from(), await comm_a.receive_json_from()]
        types_a = {m["type"] for m in msgs_a}
        self.assertEqual(types_a, {"bus_update", "sharing_stopped"})
        for m in msgs_a:
            self.assertEqual(m["active_broadcasters"], 1)
        bcast_b_after_stop = await comm_b.receive_json_from()
        self.assertEqual(bcast_b_after_stop["type"], "bus_update")
        self.assertEqual(bcast_b_after_stop["active_broadcasters"], 1)

        # Keepalive ping/pong
        await comm_a.send_json_to({"type": "ping"})
        pong = await comm_a.receive_json_from()
        self.assertEqual(pong["type"], "pong")

        await comm_a.disconnect()
        await comm_b.disconnect()

    async def test_offline_after_two_minutes_without_ping(self):
        old_ts = timezone.now() - timedelta(seconds=OFFLINE_TIMEOUT_SECONDS + 30)
        await self._create_old_ping(old_ts)

        comm = WebsocketCommunicator(self.app, "/ws/bus/21G/")
        connected, _ = await comm.connect()
        self.assertTrue(connected)

        snapshot = await comm.receive_json_from()
        self.assertEqual(snapshot["status"], "offline")
        self.assertEqual(snapshot["status_label"], "Offline / Signal Lost")
        self.assertGreaterEqual(snapshot["last_updated_seconds_ago"], OFFLINE_TIMEOUT_SECONDS)

        await comm.disconnect()

    def test_runtime_state_transitions_offline_after_timeout(self):
        state = ROUTE_REGISTRY.get("21G")
        t0 = 1_000_000.0
        state.last_ping_ts = t0
        state.last_lat = 13.0212
        state.last_lng = 80.2230
        state.speed_samples.append((t0, 22.0))
        state.speed_samples.append((t0 - 350.0, 60.0))  # Older than 5 min -> pruned

        snap_live = state.build_snapshot(t0 + 60.0)
        self.assertEqual(snap_live["status"], "live")
        self.assertAlmostEqual(snap_live["rolling_avg_speed_kmph"], 22.0, places=1)

        snap_offline = state.build_snapshot(t0 + OFFLINE_TIMEOUT_SECONDS + 5.0)
        self.assertEqual(snap_offline["status"], "offline")
        self.assertEqual(snap_offline["status_label"], "Offline / Signal Lost")

    @staticmethod
    async def _create_old_ping(ts):
        from channels.db import database_sync_to_async

        @database_sync_to_async
        def _create():
            route = BusRoute.objects.get(route_number="21G")
            LiveBusPing.objects.create(
                route=route,
                latitude=13.0212,
                longitude=80.2230,
                speed_kmph=25.0,
                heading=180.0,
                accuracy_meters=12.0,
                timestamp=ts,
            )

        await _create()
