"""
Fetch Chennai MTC bus route relations from the public OpenStreetMap Overpass API.

Usage:
    python manage.py fetch_osm_mtc
    python manage.py fetch_osm_mtc --timeout 60 --clear-old
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from tracker.importers import bulk_upsert_routes

DEFAULT_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CHENNAI_BBOX = "12.70,80.00,13.25,80.35"

OVERPASS_QUERY_TEMPLATE = """
[out:json][timeout:{timeout}];
(
  relation["type"="route"]["route"="bus"]["network"~"MTC",i]({bbox});
);
out body;
>;
out skel qt;
"""


def parse_overpass_mtc_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert Overpass API JSON elements into importer route_spec dictionaries."""
    elements = payload.get("elements") or []
    nodes_by_id: dict[int, dict[str, Any]] = {}
    relations: list[dict[str, Any]] = []

    for el in elements:
        el_type = el.get("type")
        if el_type == "node" and "lat" in el and "lon" in el:
            nodes_by_id[int(el["id"])] = el
        elif el_type == "relation":
            relations.append(el)

    route_specs: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for rel in relations:
        tags = rel.get("tags") or {}
        ref = (tags.get("ref") or "").strip().upper()
        if not ref or ref in seen_codes:
            continue

        stops: list[dict[str, Any]] = []
        seq = 1
        for member in rel.get("members") or []:
            if member.get("type") != "node":
                continue
            role = (member.get("role") or "").lower()
            if role and not any(k in role for k in ("stop", "platform")):
                continue
            node = nodes_by_id.get(int(member.get("ref", -1)))
            if node is None:
                continue
            node_tags = node.get("tags") or {}
            stop_name = (
                node_tags.get("name")
                or node_tags.get("name:en")
                or node_tags.get("ref")
                or f"Stop {seq}"
            ).strip()
            stops.append(
                {
                    "name": stop_name,
                    "latitude": float(node["lat"]),
                    "longitude": float(node["lon"]),
                    "sequence_order": seq,
                }
            )
            seq += 1

        if len(stops) < 2:
            # Skip incomplete relations with fewer than two mapped stop nodes
            continue

        seen_codes.add(ref)
        origin = (tags.get("from") or stops[0]["name"]).strip()
        destination = (tags.get("to") or stops[-1]["name"]).strip()

        route_specs.append(
            {
                "route_number": ref,
                "origin": origin,
                "destination": destination,
                "frequency_mins": 15,
                "avg_trip_duration_mins": max(20, min(150, len(stops) * 5)),
                "stops": stops,
            }
        )

    return route_specs


class Command(BaseCommand):
    help = (
        "Fetch Chennai MTC bus route relations from OpenStreetMap Overpass API "
        "and upsert routes and stops into the database."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--endpoint",
            default=DEFAULT_OVERPASS_URL,
            help=f"Overpass API endpoint URL (default: {DEFAULT_OVERPASS_URL}).",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            default=45,
            help="Request timeout in seconds (default: 45).",
        )
        parser.add_argument(
            "--clear-old",
            action="store_true",
            help="Clear existing routes before inserting fetched OSM routes.",
        )

    def handle(self, *args, **options):
        endpoint = options["endpoint"]
        timeout = max(10, int(options["timeout"]))
        clear_old = options["clear_old"]

        query = OVERPASS_QUERY_TEMPLATE.format(timeout=timeout, bbox=CHENNAI_BBOX).strip()
        body = urllib.parse.urlencode({"data": query}).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "User-Agent": "NammaOoruVandi/1.0 (Chennai Public Bus Tracker)",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )

        self.stdout.write(f"Querying OpenStreetMap Overpass API ({endpoint}) for Chennai MTC routes...")

        try:
            with urllib.request.urlopen(request, timeout=timeout + 10) as response:
                raw_data = response.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CommandError(f"Overpass API request failed: {exc}") from exc

        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError as exc:
            raise CommandError(f"Invalid JSON received from Overpass API: {exc}") from exc

        route_specs = parse_overpass_mtc_payload(payload)
        if not route_specs:
            self.stdout.write(
                self.style.WARNING(
                    "No complete Chennai MTC bus route relations were returned by Overpass."
                )
            )
            return

        summary = bulk_upsert_routes(
            route_specs,
            source="osm",
            is_verified=True,
            clear_old=clear_old,
        )

        self.stdout.write(
            self.style.SUCCESS(
                "OSM MTC sync complete — "
                f"routes added: {summary.routes_added}, "
                f"routes updated: {summary.routes_updated}, "
                f"stops added: {summary.stops_added}, "
                f"stops updated: {summary.stops_updated}."
            )
        )
