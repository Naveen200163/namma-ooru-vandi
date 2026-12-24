"""Geospatial, ETA, validation, and payload utilities for Namma Ooru Vandi."""

from __future__ import annotations

import math
import re
from datetime import datetime, time as dt_time
from typing import Any, Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

EARTH_RADIUS_KM = 6371.0
MAX_VALID_SPEED_KMPH = 100.0
MAX_ACCURACY_METERS = 150.0
ROLLING_SPEED_WINDOW_SECONDS = 300  # 5 minutes
OFFLINE_TIMEOUT_SECONDS = 120  # 2 minutes
MIN_FALLBACK_SPEED_KMPH = 15.0  # Standstill traffic fallback so ETA is never inf/NaN
STOP_ARRIVAL_RADIUS_KM = 0.08  # 80 meters

_ROUTE_SANITIZE_RE = re.compile(r"[^A-Z0-9_-]+")


def normalize_route_number(raw: str | None) -> str:
    """Normalize a bus route code to uppercase alphanumeric form (max 20 chars)."""
    if not raw:
        return ""
    cleaned = _ROUTE_SANITIZE_RE.sub("", str(raw).strip().upper())
    return cleaned[:20]


def is_valid_coordinates(lat: Any, lng: Any) -> bool:
    """Return True if latitude/longitude are finite floats within WGS84 bounds."""
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        return False
    return -90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the great-circle distance in kilometres using the Haversine formula."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    sin_dphi = math.sin(delta_phi / 2.0)
    sin_dlambda = math.sin(delta_lambda / 2.0)
    a = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * sin_dlambda * sin_dlambda
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def calculate_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate initial compass bearing (0-360 deg) from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_lambda = math.radians(lon2 - lon1)

    y = math.sin(delta_lambda) * math.cos(phi2)
    x = (
        math.cos(phi1) * math.sin(phi2)
        - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lambda)
    )
    bearing = math.degrees(math.atan2(y, x))
    return (bearing + 360.0) % 360.0


def angular_difference_deg(angle_a: float, angle_b: float) -> float:
    """Return smallest angular difference in [0, 180] degrees."""
    diff = abs((angle_a - angle_b + 180.0) % 360.0 - 180.0)
    return diff


def calculate_speed_kmph(
    prev_lat: float,
    prev_lng: float,
    prev_ts: float,
    curr_lat: float,
    curr_lng: float,
    curr_ts: float,
) -> float | None:
    """Compute speed in km/h between two GPS fixes, or None if elapsed time <= 0."""
    dt_seconds = curr_ts - prev_ts
    if dt_seconds <= 0.0:
        return None
    dist_km = haversine_km(prev_lat, prev_lng, curr_lat, curr_lng)
    return (dist_km / dt_seconds) * 3600.0


def calculate_eta_minutes(
    distance_km: float | None,
    rolling_avg_speed_kmph: float | None,
) -> float | None:
    """
    Calculate ETA in minutes:
        ETA = distance_km / rolling_avg_speed_kmph * 60

    Falls back to MIN_FALLBACK_SPEED_KMPH (15 km/h) when the bus is stopped or
    speed is unavailable/non-finite so ETA is never infinity or NaN.
    """
    if distance_km is None:
        return None
    try:
        dist = float(distance_km)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(dist) or dist < 0.0:
        return None

    effective_speed = MIN_FALLBACK_SPEED_KMPH
    if rolling_avg_speed_kmph is not None:
        try:
            spd = float(rolling_avg_speed_kmph)
        except (TypeError, ValueError):
            spd = 0.0
        if math.isfinite(spd) and spd >= 1.0:
            effective_speed = spd

    eta = (dist / effective_speed) * 60.0
    if not math.isfinite(eta):
        return None
    return round(eta, 1)


def _segment_progress_past_stop(
    bus_lat: float,
    bus_lng: float,
    stop_lat: float,
    stop_lng: float,
    next_lat: float,
    next_lng: float,
) -> bool:
    """Return True if bus projects past `stop` toward `next` along local tangent plane."""
    cos_lat = math.cos(math.radians(stop_lat))
    ab_x = (next_lng - stop_lng) * cos_lat
    ab_y = next_lat - stop_lat
    ap_x = (bus_lng - stop_lng) * cos_lat
    ap_y = bus_lat - stop_lat
    ab_len_sq = ab_x * ab_x + ab_y * ab_y
    if ab_len_sq <= 1e-12:
        return False
    dot = ap_x * ab_x + ap_y * ab_y
    return dot > 0.0


def _stop_field(stop: Any, field: str) -> Any:
    if isinstance(stop, dict):
        return stop[field]
    return getattr(stop, field)


def find_next_stop(
    lat: float,
    lng: float,
    stops: Iterable[Any],
    heading: float | None = None,
) -> tuple[dict[str, Any] | None, float | None]:
    """
    Determine the next upcoming BusStop along `sequence_order` and Haversine distance (km).

    Handles:
    - Empty stop lists -> (None, None)
    - Bus at final stop -> returns final stop
    - Bus within 80 m of a stop -> advances to the following stop
    - Bus heading away from the nearest stop toward the next stop -> advances to next stop
    - Bus projected past the nearest stop along the route segment -> advances to next stop
    """
    ordered = sorted(
        (
            {
                "name": _stop_field(s, "name"),
                "latitude": float(_stop_field(s, "latitude")),
                "longitude": float(_stop_field(s, "longitude")),
                "sequence_order": int(_stop_field(s, "sequence_order")),
            }
            for s in stops
        ),
        key=lambda item: item["sequence_order"],
    )
    if not ordered:
        return None, None

    if len(ordered) == 1:
        dist = haversine_km(lat, lng, ordered[0]["latitude"], ordered[0]["longitude"])
        return ordered[0], round(dist, 2)

    distances = [
        haversine_km(lat, lng, stop["latitude"], stop["longitude"]) for stop in ordered
    ]
    nearest_idx = min(range(len(ordered)), key=lambda i: distances[i])

    # Already at the final stop in sequence
    if nearest_idx >= len(ordered) - 1:
        return ordered[-1], round(distances[-1], 2)

    nearest_stop = ordered[nearest_idx]
    following_stop = ordered[nearest_idx + 1]

    # Inside arrival radius of nearest stop -> target the next stop in sequence
    if distances[nearest_idx] <= STOP_ARRIVAL_RADIUS_KM:
        return following_stop, round(distances[nearest_idx + 1], 2)

    # Check if nearest stop is already behind the bus based on compass heading
    if heading is not None and math.isfinite(heading):
        bearing_to_nearest = calculate_bearing(
            lat, lng, nearest_stop["latitude"], nearest_stop["longitude"]
        )
        bearing_to_following = calculate_bearing(
            lat, lng, following_stop["latitude"], following_stop["longitude"]
        )
        diff_nearest = angular_difference_deg(heading, bearing_to_nearest)
        diff_following = angular_difference_deg(heading, bearing_to_following)
        if diff_nearest > 100.0 and diff_following < diff_nearest:
            return following_stop, round(distances[nearest_idx + 1], 2)
        return nearest_stop, round(distances[nearest_idx], 2)

    # When heading is unavailable, use segment projection for intermediate stops
    if nearest_idx > 0 or _segment_progress_past_stop(
        lat,
        lng,
        nearest_stop["latitude"],
        nearest_stop["longitude"],
        following_stop["latitude"],
        following_stop["longitude"],
    ):
        if _segment_progress_past_stop(
            lat,
            lng,
            nearest_stop["latitude"],
            nearest_stop["longitude"],
            following_stop["latitude"],
            following_stop["longitude"],
        ):
            return following_stop, round(distances[nearest_idx + 1], 2)

    return nearest_stop, round(distances[nearest_idx], 2)


def average_coordinates(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Return arithmetic mean of (lat, lng) coordinates to reduce GPS jitter."""
    if not points:
        raise ValueError("Cannot average an empty list of coordinates.")
    count = float(len(points))
    avg_lat = sum(p[0] for p in points) / count
    avg_lng = sum(p[1] for p in points) / count
    return avg_lat, avg_lng


def average_heading(headings: list[float]) -> float | None:
    """Return circular mean heading (0-360 deg) for non-empty headings."""
    valid = [h for h in headings if h is not None and math.isfinite(h)]
    if not valid:
        return None
    sin_sum = sum(math.sin(math.radians(h)) for h in valid)
    cos_sum = sum(math.cos(math.radians(h)) for h in valid)
    if abs(sin_sum) < 1e-9 and abs(cos_sum) < 1e-9:
        return round(valid[-1] % 360.0, 1)
    return round((math.degrees(math.atan2(sin_sum, cos_sum)) + 360.0) % 360.0, 1)


def compute_route_telemetry(
    route_number: str,
    lat: float,
    lng: float,
    stops: Iterable[Any],
    rolling_avg_speed_kmph: float,
    heading: float | None = None,
    accuracy_meters: float | None = None,
    active_broadcasters: int = 0,
    last_updated_seconds_ago: float = 0.0,
    status: str = "live",
    instant_speed_kmph: float | None = None,
    last_ping_iso: str | None = None,
) -> dict[str, Any]:
    """Build the standardized JSON telemetry broadcast payload."""
    next_stop, distance_km = find_next_stop(lat, lng, stops, heading=heading)
    eta_minutes = calculate_eta_minutes(distance_km, rolling_avg_speed_kmph)

    status_labels = {
        "live": "Live",
        "offline": "Offline / Signal Lost",
        "waiting": "Waiting for GPS",
    }

    safe_rolling_speed = (
        round(rolling_avg_speed_kmph, 1)
        if rolling_avg_speed_kmph is not None and math.isfinite(rolling_avg_speed_kmph)
        else 0.0
    )
    safe_live_speed = (
        round(instant_speed_kmph, 1)
        if instant_speed_kmph is not None and math.isfinite(instant_speed_kmph)
        else safe_rolling_speed
    )

    stop_timeline = build_live_stop_timeline(
        lat=lat,
        lng=lng,
        stops=stops,
        rolling_avg_speed_kmph=safe_rolling_speed,
        next_stop_sequence=next_stop["sequence_order"] if next_stop else None,
    )

    return {
        "type": "bus_update",
        "mode": "live",
        "badge_label": "LIVE GPS",
        "route_number": route_number,
        "status": status,
        "status_label": status_labels.get(status, "Live"),
        "latitude": round(lat, 6),
        "longitude": round(lng, 6),
        "heading": round(heading % 360.0, 1) if heading is not None and math.isfinite(heading) else None,
        "accuracy_meters": round(accuracy_meters, 1) if accuracy_meters is not None and math.isfinite(accuracy_meters) else None,
        "live_speed_kmph": safe_live_speed,
        "rolling_avg_speed_kmph": safe_rolling_speed,
        "next_stop_name": next_stop["name"] if next_stop else None,
        "next_stop_sequence": next_stop["sequence_order"] if next_stop else None,
        "next_stop_lat": next_stop["latitude"] if next_stop else None,
        "next_stop_lng": next_stop["longitude"] if next_stop else None,
        "distance_km": distance_km,
        "eta_minutes": eta_minutes,
        "last_updated_seconds_ago": max(0, int(round(last_updated_seconds_ago))),
        "active_broadcasters": max(0, int(active_broadcasters)),
        "last_ping_iso": last_ping_iso,
        "stop_timeline": stop_timeline,
    }


def _ordered_stops(stops: Iterable[Any]) -> list[dict[str, Any]]:
    """Convert stop model instances or dicts into a sorted list of plain dicts."""
    return sorted(
        (
            {
                "name": _stop_field(s, "name"),
                "latitude": float(_stop_field(s, "latitude")),
                "longitude": float(_stop_field(s, "longitude")),
                "sequence_order": int(_stop_field(s, "sequence_order")),
            }
            for s in stops
        ),
        key=lambda item: item["sequence_order"],
    )


def build_live_stop_timeline(
    lat: float,
    lng: float,
    stops: Iterable[Any],
    rolling_avg_speed_kmph: float | None,
    next_stop_sequence: int | None = None,
) -> list[dict[str, Any]]:
    """Build per-stop timeline status & ETA list relative to a live bus fix."""
    ordered = _ordered_stops(stops)
    if not ordered:
        return []

    if next_stop_sequence is None:
        next_stop, _ = find_next_stop(lat, lng, ordered)
        next_stop_sequence = next_stop["sequence_order"] if next_stop else None

    timeline: list[dict[str, Any]] = []
    cumulative_from_next = 0.0
    prev_stop_lat: float | None = None
    prev_stop_lng: float | None = None
    reached_next = False

    for stop in ordered:
        seq = stop["sequence_order"]
        if next_stop_sequence is not None and seq < next_stop_sequence:
            timeline.append(
                {
                    "sequence_order": seq,
                    "name": stop["name"],
                    "latitude": stop["latitude"],
                    "longitude": stop["longitude"],
                    "status": "passed",
                    "distance_km": None,
                    "eta_minutes": None,
                }
            )
            continue

        if not reached_next:
            reached_next = True
            dist_km = haversine_km(lat, lng, stop["latitude"], stop["longitude"])
            cumulative_from_next = dist_km
            status = "current"
        else:
            assert prev_stop_lat is not None and prev_stop_lng is not None
            cumulative_from_next += haversine_km(
                prev_stop_lat, prev_stop_lng, stop["latitude"], stop["longitude"]
            )
            status = "upcoming"

        prev_stop_lat = stop["latitude"]
        prev_stop_lng = stop["longitude"]
        eta = calculate_eta_minutes(cumulative_from_next, rolling_avg_speed_kmph)

        timeline.append(
            {
                "sequence_order": seq,
                "name": stop["name"],
                "latitude": stop["latitude"],
                "longitude": stop["longitude"],
                "status": status,
                "distance_km": round(cumulative_from_next, 2),
                "eta_minutes": eta,
            }
        )

    return timeline


def _time_to_minutes(value: dt_time) -> float:
    return value.hour * 60.0 + value.minute + value.second / 60.0


def _minutes_to_hhmm(total_minutes: float) -> str:
    wrapped = int(round(total_minutes)) % (24 * 60)
    hours, minutes = divmod(wrapped, 60)
    return f"{hours:02d}:{minutes:02d}"


def compute_scheduled_estimate(
    route_number: str,
    stops: Iterable[Any],
    first_bus_time: dt_time,
    last_bus_time: dt_time,
    frequency_mins: int = 15,
    avg_trip_duration_mins: int = 60,
    now_ist: datetime | None = None,
) -> dict[str, Any] | None:
    """
    Compute a bus's estimated scheduled position along its ordered stops using
    the current IST time (`Asia/Kolkata`) and timetable headway.

    Returns None when the route has no configured stops.
    """
    ordered = _ordered_stops(stops)
    if not ordered:
        return None

    if now_ist is None:
        now_dt = datetime.now(tz=IST)
    elif now_ist.tzinfo is None:
        now_dt = now_ist.replace(tzinfo=IST)
    else:
        now_dt = now_ist.astimezone(IST)

    freq = max(1, int(frequency_mins or 15))
    duration = max(5, int(avg_trip_duration_mins or 60))
    first_min = _time_to_minutes(first_bus_time)
    last_min = _time_to_minutes(last_bus_time)
    if last_min < first_min:
        last_min = first_min
    now_min = _time_to_minutes(now_dt.timetz().replace(tzinfo=None))

    # Build cumulative Haversine distance along the route polyline
    cumulative_km: list[float] = [0.0]
    for i in range(1, len(ordered)):
        seg = haversine_km(
            ordered[i - 1]["latitude"],
            ordered[i - 1]["longitude"],
            ordered[i]["latitude"],
            ordered[i]["longitude"],
        )
        cumulative_km.append(cumulative_km[-1] + seg)
    total_distance_km = cumulative_km[-1]
    scheduled_speed_kmph = (
        round((total_distance_km / duration) * 60.0, 1)
        if total_distance_km > 0.0
        else MIN_FALLBACK_SPEED_KMPH
    )

    # Determine whether a scheduled bus is currently en route
    active_end_min = last_min + duration
    in_service = first_min <= now_min <= active_end_min

    if not in_service:
        origin = ordered[0]
        next_stop = ordered[1] if len(ordered) > 1 else origin
        dist_next = haversine_km(
            origin["latitude"],
            origin["longitude"],
            next_stop["latitude"],
            next_stop["longitude"],
        )
        timeline = [
            {
                "sequence_order": s["sequence_order"],
                "name": s["name"],
                "latitude": s["latitude"],
                "longitude": s["longitude"],
                "status": "current" if idx == 0 else "upcoming",
                "distance_km": round(cumulative_km[idx], 2),
                "eta_minutes": round((cumulative_km[idx] / total_distance_km) * duration, 1)
                if total_distance_km > 0.0
                else 0.0,
            }
            for idx, s in enumerate(ordered)
        ]
        return {
            "mode": "scheduled",
            "badge_label": "SCHEDULED EST.",
            "route_number": route_number,
            "in_service": False,
            "status_label": f"Service resumes at {_minutes_to_hhmm(first_min)} IST",
            "current_ist_time": now_dt.strftime("%H:%M IST"),
            "last_departure_time": None,
            "next_departure_time": _minutes_to_hhmm(first_min),
            "progress_percent": 0.0,
            "latitude": round(origin["latitude"], 6),
            "longitude": round(origin["longitude"], 6),
            "heading": calculate_bearing(
                origin["latitude"],
                origin["longitude"],
                next_stop["latitude"],
                next_stop["longitude"],
            )
            if len(ordered) > 1
            else 0.0,
            "estimated_speed_kmph": 0.0,
            "current_stop_name": origin["name"],
            "current_stop_sequence": origin["sequence_order"],
            "next_stop_name": next_stop["name"],
            "next_stop_sequence": next_stop["sequence_order"],
            "distance_km": round(dist_next, 2),
            "eta_minutes": None,
            "total_route_km": round(total_distance_km, 2),
            "frequency_mins": freq,
            "avg_trip_duration_mins": duration,
            "first_bus_time": _minutes_to_hhmm(first_min),
            "last_bus_time": _minutes_to_hhmm(last_min),
            "stop_timeline": timeline,
        }

    # Find most recent departure <= now_min (clamped to last_min so final trip completes)
    trips_since_first = int((min(now_min, last_min) - first_min) // freq)
    latest_departure_min = first_min + trips_since_first * freq
    elapsed_min = max(0.0, now_min - latest_departure_min)
    progress = min(1.0, max(0.0, elapsed_min / duration))

    next_dep_min = latest_departure_min + freq
    next_departure_str = _minutes_to_hhmm(next_dep_min) if next_dep_min <= last_min else None

    target_dist_km = progress * total_distance_km

    # Interpolate position along the exact ordered stop segment
    seg_idx = 0
    if len(ordered) > 1 and total_distance_km > 0.0:
        for i in range(len(ordered) - 1):
            if cumulative_km[i + 1] >= target_dist_km:
                seg_idx = i
                break
        else:
            seg_idx = len(ordered) - 2

        seg_start = ordered[seg_idx]
        seg_end = ordered[seg_idx + 1]
        seg_len = cumulative_km[seg_idx + 1] - cumulative_km[seg_idx]
        local_t = (
            (target_dist_km - cumulative_km[seg_idx]) / seg_len if seg_len > 0.0 else 0.0
        )
        local_t = min(1.0, max(0.0, local_t))

        lat = seg_start["latitude"] + (seg_end["latitude"] - seg_start["latitude"]) * local_t
        lng = seg_start["longitude"] + (seg_end["longitude"] - seg_start["longitude"]) * local_t
        heading = calculate_bearing(
            seg_start["latitude"],
            seg_start["longitude"],
            seg_end["latitude"],
            seg_end["longitude"],
        )
        next_idx = seg_idx + 1
    else:
        lat = ordered[0]["latitude"]
        lng = ordered[0]["longitude"]
        heading = 0.0
        next_idx = 0

    current_stop = ordered[seg_idx]
    next_stop = ordered[next_idx]
    dist_to_next = max(0.0, cumulative_km[next_idx] - target_dist_km)
    eta_to_next = (
        round((dist_to_next / total_distance_km) * duration, 1)
        if total_distance_km > 0.0
        else 0.0
    )

    timeline = []
    for idx, stop in enumerate(ordered):
        if idx < next_idx:
            status = "passed"
            dist_from_bus = None
            eta_min = None
            scheduled_arr = _minutes_to_hhmm(
                latest_departure_min
                + ((cumulative_km[idx] / total_distance_km) * duration if total_distance_km > 0.0 else 0.0)
            )
        else:
            dist_from_bus = round(max(0.0, cumulative_km[idx] - target_dist_km), 2)
            eta_min = (
                round((dist_from_bus / total_distance_km) * duration, 1)
                if total_distance_km > 0.0
                else 0.0
            )
            status = "current" if idx == next_idx else "upcoming"
            scheduled_arr = _minutes_to_hhmm(latest_departure_min + elapsed_min + eta_min)

        timeline.append(
            {
                "sequence_order": stop["sequence_order"],
                "name": stop["name"],
                "latitude": stop["latitude"],
                "longitude": stop["longitude"],
                "status": status,
                "distance_km": dist_from_bus,
                "eta_minutes": eta_min,
                "scheduled_time": scheduled_arr,
            }
        )

    return {
        "mode": "scheduled",
        "badge_label": "SCHEDULED EST.",
        "route_number": route_number,
        "in_service": True,
        "status_label": f"Timetable est. (departed {_minutes_to_hhmm(latest_departure_min)} IST)",
        "current_ist_time": now_dt.strftime("%H:%M IST"),
        "last_departure_time": _minutes_to_hhmm(latest_departure_min),
        "next_departure_time": next_departure_str,
        "progress_percent": round(progress * 100.0, 1),
        "latitude": round(lat, 6),
        "longitude": round(lng, 6),
        "heading": round(heading, 1),
        "estimated_speed_kmph": scheduled_speed_kmph,
        "current_stop_name": current_stop["name"],
        "current_stop_sequence": current_stop["sequence_order"],
        "next_stop_name": next_stop["name"],
        "next_stop_sequence": next_stop["sequence_order"],
        "distance_km": round(dist_to_next, 2),
        "eta_minutes": eta_to_next,
        "total_route_km": round(total_distance_km, 2),
        "frequency_mins": freq,
        "avg_trip_duration_mins": duration,
        "first_bus_time": _minutes_to_hhmm(first_min),
        "last_bus_time": _minutes_to_hhmm(last_min),
        "stop_timeline": timeline,
    }
