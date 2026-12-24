"""
High-speed bulk importer for GTFS archives/directories and CSV transit files.

Reused by both the `import_gtfs` / `fetch_osm_mtc` management commands and the
Django Admin browser upload view so imports stay atomic, fast, and idempotent.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import time as dt_time
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from django.db import transaction

from .models import BusRoute, BusStop
from .utils import is_valid_coordinates, normalize_route_number

BATCH_SIZE = 500


@dataclass
class ImportSummary:
    """Counts and non-fatal warnings produced by a bulk transit import."""

    routes_added: int = 0
    routes_updated: int = 0
    stops_added: int = 0
    stops_updated: int = 0
    routes_cleared: int = 0
    warnings: list[str] = field(default_factory=list)


def _parse_time_str(raw: str | None, default: dt_time | None = None) -> dt_time | None:
    if not raw:
        return default
    parts = raw.strip().split(":")
    if len(parts) < 2:
        return default
    try:
        hour = int(parts[0]) % 24
        minute = int(parts[1]) % 60
        second = int(parts[2]) % 60 if len(parts) >= 3 else 0
        return dt_time(hour, minute, second)
    except (TypeError, ValueError):
        return default


def _parse_gtfs_minutes(raw: str | None) -> int | None:
    """Parse GTFS HH:MM:SS (may exceed 24:00:00) into total minutes."""
    if not raw:
        return None
    parts = raw.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        return hours * 60 + minutes
    except (TypeError, ValueError):
        return None


def _minutes_to_time(total_minutes: int | None, fallback: dt_time) -> dt_time:
    if total_minutes is None:
        return fallback
    wrapped = total_minutes % (24 * 60)
    h, m = divmod(wrapped, 60)
    return dt_time(h, m)


def _parse_int(raw: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        val = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def bulk_upsert_routes(
    route_specs: list[dict[str, Any]],
    *,
    source: str = "gtfs",
    is_verified: bool = True,
    clear_old: bool = False,
) -> ImportSummary:
    """
    Atomically upsert routes and ordered stops using `bulk_create`/`bulk_update`.

    Each entry in `route_specs` must contain:
      - route_number (str)
      - origin (str, optional)
      - destination (str, optional)
      - first_bus_time (datetime.time, optional)
      - last_bus_time (datetime.time, optional)
      - frequency_mins (int, optional)
      - avg_trip_duration_mins (int, optional)
      - stops: list of {name, latitude, longitude, sequence_order}
    """
    summary = ImportSummary()
    normalized_specs: dict[str, dict[str, Any]] = {}

    for spec in route_specs:
        code = normalize_route_number(spec.get("route_number"))
        if not code:
            continue

        valid_stops = []
        for idx, s in enumerate(spec.get("stops") or [], start=1):
            name = str(s.get("name") or "").strip()[:160]
            lat = s.get("latitude")
            lng = s.get("longitude")
            if not name or not is_valid_coordinates(lat, lng):
                continue
            try:
                seq_raw = int(s.get("sequence_order", idx))
            except (TypeError, ValueError):
                seq_raw = idx
            valid_stops.append(
                {
                    "name": name,
                    "latitude": float(lat),
                    "longitude": float(lng),
                    "raw_seq": seq_raw,
                }
            )

        valid_stops.sort(key=lambda item: item["raw_seq"])
        ordered_stops = [
            {
                "name": s["name"],
                "latitude": s["latitude"],
                "longitude": s["longitude"],
                "sequence_order": seq,
            }
            for seq, s in enumerate(valid_stops, start=1)
        ]

        origin = str(spec.get("origin") or "").strip()[:120]
        destination = str(spec.get("destination") or "").strip()[:120]
        if not origin and ordered_stops:
            origin = ordered_stops[0]["name"][:120]
        if not destination and ordered_stops:
            destination = ordered_stops[-1]["name"][:120]

        normalized_specs[code] = {
            "route_number": code,
            "origin": origin,
            "destination": destination,
            "first_bus_time": spec.get("first_bus_time") or dt_time(5, 0),
            "last_bus_time": spec.get("last_bus_time") or dt_time(22, 30),
            "frequency_mins": _parse_int(spec.get("frequency_mins"), 15, 1, 240),
            "avg_trip_duration_mins": _parse_int(
                spec.get("avg_trip_duration_mins"), 60, 5, 360
            ),
            "stops": ordered_stops,
        }

    if not normalized_specs:
        summary.warnings.append("No valid routes were found to import.")
        return summary

    with transaction.atomic():
        if clear_old:
            summary.routes_cleared = BusRoute.objects.count()
            BusStop.objects.all().delete()
            BusRoute.objects.all().delete()

        existing_routes = {
            r.route_number: r
            for r in BusRoute.objects.filter(route_number__in=list(normalized_specs.keys()))
        }

        to_create_routes: list[BusRoute] = []
        to_update_routes: list[BusRoute] = []

        for code, spec in normalized_specs.items():
            if code in existing_routes:
                route_obj = existing_routes[code]
                route_obj.origin = spec["origin"]
                route_obj.destination = spec["destination"]
                route_obj.first_bus_time = spec["first_bus_time"]
                route_obj.last_bus_time = spec["last_bus_time"]
                route_obj.frequency_mins = spec["frequency_mins"]
                route_obj.avg_trip_duration_mins = spec["avg_trip_duration_mins"]
                route_obj.is_active = True
                route_obj.is_verified = is_verified
                route_obj.source = source
                to_update_routes.append(route_obj)
            else:
                to_create_routes.append(
                    BusRoute(
                        route_number=code,
                        origin=spec["origin"],
                        destination=spec["destination"],
                        first_bus_time=spec["first_bus_time"],
                        last_bus_time=spec["last_bus_time"],
                        frequency_mins=spec["frequency_mins"],
                        avg_trip_duration_mins=spec["avg_trip_duration_mins"],
                        is_active=True,
                        is_verified=is_verified,
                        source=source,
                    )
                )

        if to_create_routes:
            BusRoute.objects.bulk_create(to_create_routes, batch_size=BATCH_SIZE)
            summary.routes_added = len(to_create_routes)

        if to_update_routes:
            BusRoute.objects.bulk_update(
                to_update_routes,
                [
                    "origin",
                    "destination",
                    "first_bus_time",
                    "last_bus_time",
                    "frequency_mins",
                    "avg_trip_duration_mins",
                    "is_active",
                    "is_verified",
                    "source",
                ],
                batch_size=BATCH_SIZE,
            )
            summary.routes_updated = len(to_update_routes)

        # Reload route PK map cleanly (SQLite + PostgreSQL compatible)
        route_map = {
            r.route_number: r
            for r in BusRoute.objects.filter(route_number__in=list(normalized_specs.keys()))
        }

        # Existing stops keyed by (route_id, sequence_order)
        existing_stops: dict[tuple[int, int], BusStop] = {
            (s.route_id, s.sequence_order): s
            for s in BusStop.objects.filter(route_id__in=[r.id for r in route_map.values()])
        }

        to_create_stops: list[BusStop] = []
        to_update_stops: list[BusStop] = []
        stale_stop_ids: list[int] = []

        for code, spec in normalized_specs.items():
            route_obj = route_map[code]
            seen_seqs: set[int] = set()

            for stop_spec in spec["stops"]:
                seq = stop_spec["sequence_order"]
                seen_seqs.add(seq)
                key = (route_obj.id, seq)
                if key in existing_stops:
                    stop_obj = existing_stops[key]
                    if (
                        stop_obj.name != stop_spec["name"]
                        or stop_obj.latitude != stop_spec["latitude"]
                        or stop_obj.longitude != stop_spec["longitude"]
                    ):
                        stop_obj.name = stop_spec["name"]
                        stop_obj.latitude = stop_spec["latitude"]
                        stop_obj.longitude = stop_spec["longitude"]
                        to_update_stops.append(stop_obj)
                    else:
                        # Count unchanged existing stop as updated/verified for clear reporting
                        summary.stops_updated += 1
                else:
                    to_create_stops.append(
                        BusStop(
                            route=route_obj,
                            name=stop_spec["name"],
                            latitude=stop_spec["latitude"],
                            longitude=stop_spec["longitude"],
                            sequence_order=seq,
                        )
                    )

            for (r_id, seq), stop_obj in existing_stops.items():
                if r_id == route_obj.id and seq not in seen_seqs:
                    stale_stop_ids.append(stop_obj.id)

        if stale_stop_ids:
            BusStop.objects.filter(id__in=stale_stop_ids).delete()

        if to_create_stops:
            BusStop.objects.bulk_create(to_create_stops, batch_size=BATCH_SIZE)
            summary.stops_added = len(to_create_stops)

        if to_update_stops:
            BusStop.objects.bulk_update(
                to_update_stops,
                ["name", "latitude", "longitude"],
                batch_size=BATCH_SIZE,
            )
            summary.stops_updated += len(to_update_stops)

    return summary


def import_csv_stream(
    text_stream: TextIO,
    *,
    clear_old: bool = False,
    source: str = "csv",
    is_verified: bool = True,
) -> ImportSummary:
    """
    Parse and bulk-import routes/stops from a CSV stream with columns:
      route_number,origin,destination,stop_name,latitude,longitude,sequence_order
    Optional schedule columns:
      first_bus_time,last_bus_time,frequency_mins,avg_trip_duration_mins
    """
    reader = csv.DictReader(text_stream)
    if not reader.fieldnames:
        raise ValueError("CSV file is empty or missing header row.")

    headers = {h.strip().lower() for h in reader.fieldnames if h}
    required = {"route_number", "stop_name", "latitude", "longitude"}
    missing = required - headers
    if missing:
        raise ValueError(f"CSV is missing required columns: {', '.join(sorted(missing))}")

    grouped: dict[str, dict[str, Any]] = {}
    for row_num, raw_row in enumerate(reader, start=2):
        row = {str(k).strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in raw_row.items() if k}
        code = normalize_route_number(row.get("route_number"))
        if not code:
            continue

        lat_raw = row.get("latitude")
        lng_raw = row.get("longitude")
        if not is_valid_coordinates(lat_raw, lng_raw):
            continue

        entry = grouped.setdefault(
            code,
            {
                "route_number": code,
                "origin": row.get("origin") or "",
                "destination": row.get("destination") or "",
                "first_bus_time": _parse_time_str(row.get("first_bus_time"), dt_time(5, 0)),
                "last_bus_time": _parse_time_str(row.get("last_bus_time"), dt_time(22, 30)),
                "frequency_mins": _parse_int(row.get("frequency_mins"), 15, 1, 240),
                "avg_trip_duration_mins": _parse_int(row.get("avg_trip_duration_mins"), 60, 5, 360),
                "stops": [],
            },
        )
        if not entry["origin"] and row.get("origin"):
            entry["origin"] = row["origin"]
        if not entry["destination"] and row.get("destination"):
            entry["destination"] = row["destination"]

        seq_raw = row.get("sequence_order")
        try:
            seq = int(seq_raw) if seq_raw not in (None, "") else len(entry["stops"]) + 1
        except (TypeError, ValueError):
            seq = len(entry["stops"]) + 1

        entry["stops"].append(
            {
                "name": row.get("stop_name") or f"Stop {seq}",
                "latitude": float(lat_raw),
                "longitude": float(lng_raw),
                "sequence_order": seq,
            }
        )

    return bulk_upsert_routes(
        list(grouped.values()),
        source=source,
        is_verified=is_verified,
        clear_old=clear_old,
    )


def _read_gtfs_table(source_obj: Path | zipfile.ZipFile, filename: str) -> list[dict[str, str]]:
    """Read a CSV file from either a GTFS directory Path or an open ZipFile."""
    if isinstance(source_obj, zipfile.ZipFile):
        match = next(
            (name for name in source_obj.namelist() if Path(name).name.lower() == filename.lower()),
            None,
        )
        if match is None:
            return []
        with source_obj.open(match) as raw:
            wrapper = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
            return list(csv.DictReader(wrapper))

    target = source_obj / filename
    if not target.is_file():
        return []
    with target.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _import_gtfs_source(
    source_obj: Path | zipfile.ZipFile,
    *,
    clear_old: bool = False,
    source_label: str = "gtfs",
    is_verified: bool = True,
) -> ImportSummary:
    routes_rows = _read_gtfs_table(source_obj, "routes.txt")
    stops_rows = _read_gtfs_table(source_obj, "stops.txt")
    trips_rows = _read_gtfs_table(source_obj, "trips.txt")
    stop_times_rows = _read_gtfs_table(source_obj, "stop_times.txt")
    calendar_rows = _read_gtfs_table(source_obj, "calendar.txt")

    if not routes_rows or not stops_rows:
        raise ValueError("GTFS archive/directory must contain non-empty routes.txt and stops.txt.")

    # Optional: identify active service_ids from calendar.txt (weekday/daily preference)
    active_services: set[str] = set()
    for row in calendar_rows:
        sid = (row.get("service_id") or "").strip()
        if not sid:
            continue
        if any((row.get(day) or "").strip() == "1" for day in (
            "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
        )):
            active_services.add(sid)

    # Index stops by stop_id
    stops_by_id: dict[str, dict[str, Any]] = {}
    for row in stops_rows:
        sid = (row.get("stop_id") or "").strip()
        lat = row.get("stop_lat")
        lng = row.get("stop_lon")
        name = (row.get("stop_name") or "").strip()
        if sid and name and is_valid_coordinates(lat, lng):
            stops_by_id[sid] = {
                "name": name,
                "latitude": float(lat),
                "longitude": float(lng),
            }

    # Index stop_times by trip_id
    stop_times_by_trip: dict[str, list[tuple[int, str, int | None]]] = defaultdict(list)
    for row in stop_times_rows:
        tid = (row.get("trip_id") or "").strip()
        sid = (row.get("stop_id") or "").strip()
        if not tid or sid not in stops_by_id:
            continue
        try:
            seq = int(row.get("stop_sequence") or 0)
        except (TypeError, ValueError):
            continue
        dep_min = _parse_gtfs_minutes(row.get("departure_time") or row.get("arrival_time"))
        stop_times_by_trip[tid].append((seq, sid, dep_min))

    for tid in stop_times_by_trip:
        stop_times_by_trip[tid].sort(key=lambda item: item[0])

    # Group trips by route_id
    trips_by_route: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in trips_rows:
        rid = (row.get("route_id") or "").strip()
        tid = (row.get("trip_id") or "").strip()
        if rid and tid:
            trips_by_route[rid].append(row)

    route_specs: list[dict[str, Any]] = []
    for row in routes_rows:
        rid = (row.get("route_id") or "").strip()
        raw_code = (row.get("route_short_name") or "").strip() or rid
        code = normalize_route_number(raw_code)
        if not code:
            continue

        route_trips = trips_by_route.get(rid, [])
        if active_services:
            filtered = [t for t in route_trips if (t.get("service_id") or "").strip() in active_services]
            if filtered:
                route_trips = filtered

        # Choose representative trip with the most stops
        best_trip = None
        best_st: list[tuple[int, str, int | None]] = []
        departure_minutes: list[int] = []

        for trip in route_trips:
            tid = (trip.get("trip_id") or "").strip()
            st_list = stop_times_by_trip.get(tid, [])
            if not st_list:
                continue
            if st_list[0][2] is not None:
                departure_minutes.append(st_list[0][2])
            if len(st_list) > len(best_st):
                best_st = st_list
                best_trip = trip

        ordered_stops = [
            {
                "name": stops_by_id[sid]["name"],
                "latitude": stops_by_id[sid]["latitude"],
                "longitude": stops_by_id[sid]["longitude"],
                "sequence_order": seq_idx,
            }
            for seq_idx, (_, sid, _) in enumerate(best_st, start=1)
        ]

        # Derive schedule metadata from trip departure times when available
        first_time = dt_time(5, 0)
        last_time = dt_time(22, 30)
        freq_mins = 15
        duration_mins = 60

        if departure_minutes:
            dep_sorted = sorted(set(departure_minutes))
            first_time = _minutes_to_time(dep_sorted[0], dt_time(5, 0))
            last_time = _minutes_to_time(dep_sorted[-1], dt_time(22, 30))
            if len(dep_sorted) >= 2:
                gaps = [b - a for a, b in zip(dep_sorted, dep_sorted[1:]) if 1 <= (b - a) <= 180]
                if gaps:
                    gaps.sort()
                    freq_mins = gaps[len(gaps) // 2]

        if best_st and best_st[0][2] is not None and best_st[-1][2] is not None:
            trip_span = best_st[-1][2] - best_st[0][2]
            if 5 <= trip_span <= 360:
                duration_mins = trip_span

        origin = ""
        destination = ""
        if ordered_stops:
            origin = ordered_stops[0]["name"]
            destination = ordered_stops[-1]["name"]
        else:
            long_name = (row.get("route_long_name") or "").strip()
            for sep in (" - ", " to ", " ↔ ", "->"):
                if sep in long_name:
                    parts = [p.strip() for p in long_name.split(sep, 1)]
                    origin, destination = parts[0], parts[1]
                    break
        if best_trip and not destination:
            destination = (best_trip.get("trip_headsign") or "").strip()

        route_specs.append(
            {
                "route_number": code,
                "origin": origin,
                "destination": destination,
                "first_bus_time": first_time,
                "last_bus_time": last_time,
                "frequency_mins": freq_mins,
                "avg_trip_duration_mins": duration_mins,
                "stops": ordered_stops,
            }
        )

    return bulk_upsert_routes(
        route_specs,
        source=source_label,
        is_verified=is_verified,
        clear_old=clear_old,
    )


def import_gtfs_zip_stream(
    file_obj: BinaryIO,
    *,
    clear_old: bool = False,
) -> ImportSummary:
    """Import a GTFS zip file from an open binary file-like object."""
    with zipfile.ZipFile(file_obj, "r") as zf:
        return _import_gtfs_source(zf, clear_old=clear_old, source_label="gtfs", is_verified=True)


def import_from_path(
    target_path: str | Path,
    *,
    file_format: str = "auto",
    clear_old: bool = False,
) -> ImportSummary:
    """Import transit data from a GTFS zip file, GTFS directory, or CSV file path."""
    path = Path(target_path)
    if not path.exists():
        raise FileNotFoundError(f"Input path does not exist: {path}")

    fmt = file_format.lower()
    if fmt == "auto":
        if path.is_dir():
            fmt = "gtfs"
        elif path.suffix.lower() == ".zip":
            fmt = "gtfs"
        elif path.suffix.lower() == ".csv":
            fmt = "csv"
        else:
            raise ValueError("Could not detect format. Pass --format gtfs or --format csv.")

    if fmt == "csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            return import_csv_stream(fh, clear_old=clear_old, source="csv", is_verified=True)

    if path.is_dir():
        return _import_gtfs_source(path, clear_old=clear_old, source_label="gtfs", is_verified=True)

    with zipfile.ZipFile(path, "r") as zf:
        return _import_gtfs_source(zf, clear_old=clear_old, source_label="gtfs", is_verified=True)
