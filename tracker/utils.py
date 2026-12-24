"""Geospatial, ETA, validation, and payload utilities for Namma Ooru Vandi."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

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

    return {
        "type": "bus_update",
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
    }
