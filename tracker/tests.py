"""Automated unit and async WebSocket tests for Namma Ooru Vandi."""

from __future__ import annotations

import math
import time
from datetime import timedelta
from unittest.mock import patch

from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from tracker.consumers import ROUTE_REGISTRY
from tracker.models import BusRoute, BusStop, LiveBusPing
from tracker.routing import websocket_urlpatterns
from tracker.utils import (
    MIN_FALLBACK_SPEED_KMPH,
    OFFLINE_TIMEOUT_SECONDS,
    calculate_eta_minutes,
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
