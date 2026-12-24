"""
Django Channels WebSocket consumer for real-time bus GPS crowdsourcing.

Handles:
- Strict GPS validation (reject speed > 100 km/h or accuracy > 150 m)
- Rolling 5-minute moving average of speed per route
- Multi-broadcaster coordinate & heading averaging to reduce jitter
- Millisecond-latency WebSocket broadcasting to ws/bus/<route_number>/
- Automatic "Offline / Signal Lost" transition after 2 minutes without pings
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.layers import get_channel_layer
from django.utils import timezone

from .models import BusRoute, LiveBusPing
from .utils import (
    MAX_ACCURACY_METERS,
    MAX_VALID_SPEED_KMPH,
    OFFLINE_TIMEOUT_SECONDS,
    ROLLING_SPEED_WINDOW_SECONDS,
    average_coordinates,
    average_heading,
    calculate_bearing,
    calculate_speed_kmph,
    compute_route_telemetry,
    haversine_km,
    is_valid_coordinates,
    normalize_route_number,
)

logger = logging.getLogger(__name__)

WATCHDOG_INTERVAL_SECONDS = 5.0


@dataclass
class BroadcasterFix:
    """Latest validated GPS fix from a single active passenger device."""

    channel_name: str
    lat: float
    lng: float
    speed_kmph: float
    heading: float | None
    accuracy_meters: float
    received_at: float


@dataclass
class RouteRuntimeState:
    """In-memory low-latency runtime state for one bus route."""

    route_number: str
    group_name: str
    stops: list[dict[str, Any]] = field(default_factory=list)
    stops_loaded_at: float = 0.0
    broadcasters: dict[str, BroadcasterFix] = field(default_factory=dict)
    listeners: set[str] = field(default_factory=set)
    speed_samples: deque[tuple[float, float]] = field(default_factory=deque)
    last_ping_ts: float | None = None
    last_ping_iso: str | None = None
    last_lat: float | None = None
    last_lng: float | None = None
    last_heading: float | None = None
    last_accuracy: float | None = None
    last_instant_speed: float = 0.0
    marked_offline: bool = False
    initialized_from_db: bool = False
    watchdog_task: asyncio.Task[None] | None = None
    watchdog_loop: asyncio.AbstractEventLoop | None = None

    def prune_stale(self, now: float) -> None:
        """Drop speed samples older than 5 minutes and broadcasters older than 2 minutes."""
        speed_cutoff = now - ROLLING_SPEED_WINDOW_SECONDS
        if self.speed_samples and (
            self.speed_samples[0][0] < speed_cutoff
            or any(ts < speed_cutoff for ts, _ in self.speed_samples)
        ):
            self.speed_samples = deque(
                (ts, spd) for ts, spd in self.speed_samples if ts >= speed_cutoff
            )

        broadcaster_cutoff = now - OFFLINE_TIMEOUT_SECONDS
        stale_channels = [
            ch for ch, fix in self.broadcasters.items() if fix.received_at < broadcaster_cutoff
        ]
        for ch in stale_channels:
            self.broadcasters.pop(ch, None)

    def rolling_avg_speed(self, now: float) -> float:
        self.prune_stale(now)
        if not self.speed_samples:
            return 0.0
        return sum(spd for _, spd in self.speed_samples) / len(self.speed_samples)

    def current_status(self, now: float) -> str:
        if self.last_ping_ts is None:
            return "waiting"
        if (now - self.last_ping_ts) >= OFFLINE_TIMEOUT_SECONDS:
            return "offline"
        return "live"

    def build_snapshot(self, now: float) -> dict[str, Any]:
        """Build the latest telemetry payload for this route."""
        self.prune_stale(now)
        status = self.current_status(now)
        if self.last_lat is None or self.last_lng is None or self.last_ping_ts is None:
            return {
                "type": "bus_update",
                "route_number": self.route_number,
                "status": "waiting",
                "status_label": "Waiting for GPS",
                "latitude": None,
                "longitude": None,
                "heading": None,
                "accuracy_meters": None,
                "live_speed_kmph": 0.0,
                "rolling_avg_speed_kmph": 0.0,
                "next_stop_name": self.stops[0]["name"] if self.stops else None,
                "next_stop_sequence": self.stops[0]["sequence_order"] if self.stops else None,
                "next_stop_lat": self.stops[0]["latitude"] if self.stops else None,
                "next_stop_lng": self.stops[0]["longitude"] if self.stops else None,
                "distance_km": None,
                "eta_minutes": None,
                "last_updated_seconds_ago": None,
                "active_broadcasters": len(self.broadcasters),
                "last_ping_iso": None,
            }

        age_seconds = max(0.0, now - self.last_ping_ts)
        return compute_route_telemetry(
            route_number=self.route_number,
            lat=self.last_lat,
            lng=self.last_lng,
            stops=self.stops,
            rolling_avg_speed_kmph=self.rolling_avg_speed(now),
            heading=self.last_heading,
            accuracy_meters=self.last_accuracy,
            active_broadcasters=len(self.broadcasters),
            last_updated_seconds_ago=age_seconds,
            status=status,
            instant_speed_kmph=self.last_instant_speed if status == "live" else 0.0,
            last_ping_iso=self.last_ping_iso,
        )


class RouteStateRegistry:
    """Process-local registry keeping per-route rolling windows and watchdogs."""

    def __init__(self) -> None:
        self._routes: dict[str, RouteRuntimeState] = {}

    def get(self, route_number: str) -> RouteRuntimeState:
        normalized = normalize_route_number(route_number)
        if normalized not in self._routes:
            self._routes[normalized] = RouteRuntimeState(
                route_number=normalized,
                group_name=f"bus_{normalized}",
            )
        return self._routes[normalized]

    def reset(self, route_number: str | None = None) -> None:
        """Clear runtime state (used cleanly in tests)."""
        targets = (
            [self._routes[route_number]]
            if route_number and route_number in self._routes
            else list(self._routes.values())
        )
        for state in targets:
            if state.watchdog_task and not state.watchdog_task.done():
                state.watchdog_task.cancel()
        if route_number:
            self._routes.pop(route_number, None)
        else:
            self._routes.clear()


ROUTE_REGISTRY = RouteStateRegistry()


@database_sync_to_async
def _fetch_route_and_recent_state(route_number: str) -> dict[str, Any]:
    """Load route stops, last known ping, and last 5 min speed history from DB."""
    route = (
        BusRoute.objects.filter(route_number=route_number)
        .prefetch_related("stops")
        .first()
    )
    if route is None:
        return {
            "stops": [],
            "recent_speeds": [],
            "latest_ping": None,
        }

    stops = [
        {
            "name": s.name,
            "latitude": float(s.latitude),
            "longitude": float(s.longitude),
            "sequence_order": int(s.sequence_order),
        }
        for s in route.stops.all().order_by("sequence_order")
    ]

    cutoff = timezone.now() - timedelta(seconds=ROLLING_SPEED_WINDOW_SECONDS)
    recent_qs = (
        LiveBusPing.objects.filter(route=route, timestamp__gte=cutoff)
        .order_by("timestamp")
        .values_list("timestamp", "speed_kmph")
    )
    recent_speeds = [(ts.timestamp(), float(spd)) for ts, spd in recent_qs]

    latest = LiveBusPing.objects.filter(route=route).order_by("-timestamp").first()
    latest_ping = None
    if latest is not None:
        latest_ping = {
            "lat": float(latest.latitude),
            "lng": float(latest.longitude),
            "speed_kmph": float(latest.speed_kmph),
            "heading": float(latest.heading) if latest.heading is not None else None,
            "accuracy_meters": float(latest.accuracy_meters),
            "timestamp": latest.timestamp.timestamp(),
            "timestamp_iso": latest.timestamp.isoformat(),
        }

    return {
        "stops": stops,
        "recent_speeds": recent_speeds,
        "latest_ping": latest_ping,
    }


@database_sync_to_async
def _persist_live_ping(
    route_number: str,
    lat: float,
    lng: float,
    speed_kmph: float,
    heading: float | None,
    accuracy_meters: float,
    timestamp_epoch: float,
) -> None:
    """Create route record on demand and store a validated real GPS ping."""
    route, _ = BusRoute.objects.get_or_create(
        route_number=route_number,
        defaults={
            "is_active": True,
            "is_verified": False,
            "source": "community",
        },
    )
    ts = datetime.fromtimestamp(timestamp_epoch, tz=dt_timezone.utc)
    LiveBusPing.objects.create(
        route=route,
        latitude=lat,
        longitude=lng,
        speed_kmph=speed_kmph,
        heading=heading,
        accuracy_meters=accuracy_meters,
        timestamp=ts,
    )


async def _run_offline_watchdog(state: RouteRuntimeState) -> None:
    """Background task that broadcasts 'Offline / Signal Lost' after 2 min of silence."""
    channel_layer = get_channel_layer()
    try:
        while state.listeners:
            await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
            if not state.listeners:
                break
            now = time.time()
            state.prune_stale(now)
            if (
                state.last_ping_ts is not None
                and not state.marked_offline
                and (now - state.last_ping_ts) >= OFFLINE_TIMEOUT_SECONDS
            ):
                state.marked_offline = True
                state.broadcasters.clear()
                payload = state.build_snapshot(now)
                if channel_layer is not None:
                    await channel_layer.group_send(
                        state.group_name,
                        {"type": "bus_broadcast", "payload": payload},
                    )
    except asyncio.CancelledError:
        return
    except Exception:
        logger.exception("Offline watchdog error on route %s", state.route_number)


class BusTrackingConsumer(AsyncWebsocketConsumer):
    """WebSocket consumer for live crowdsourced bus tracking at ws/bus/<route_number>/."""

    route_number: str = ""
    group_name: str = ""
    state: RouteRuntimeState | None = None

    async def connect(self) -> None:
        raw_route = self.scope["url_route"]["kwargs"].get("route_number", "")
        self.route_number = normalize_route_number(raw_route)
        if not self.route_number:
            await self.close(code=4001)
            return

        self.state = ROUTE_REGISTRY.get(self.route_number)
        self.group_name = self.state.group_name

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        self.state.listeners.add(self.channel_name)
        await self._ensure_state_hydrated()
        self._ensure_watchdog_running()

        # Send immediate current snapshot so UI renders right away
        snapshot = self.state.build_snapshot(time.time())
        await self.send(text_data=json.dumps(snapshot))

    async def disconnect(self, close_code: int) -> None:
        if self.state is None:
            return

        self.state.listeners.discard(self.channel_name)
        was_broadcaster = self.state.broadcasters.pop(self.channel_name, None) is not None

        await self.channel_layer.group_discard(self.group_name, self.channel_name)

        if was_broadcaster and self.state.listeners:
            payload = self.state.build_snapshot(time.time())
            await self.channel_layer.group_send(
                self.group_name,
                {"type": "bus_broadcast", "payload": payload},
            )

        if not self.state.listeners and self.state.watchdog_task:
            if not self.state.watchdog_task.done():
                self.state.watchdog_task.cancel()
            self.state.watchdog_task = None
            self.state.watchdog_loop = None

    async def receive(self, text_data: str | None = None, bytes_data: bytes | None = None) -> None:
        if not text_data or self.state is None:
            return

        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            await self._send_error("INVALID_JSON", "Malformed telemetry payload.")
            return

        if not isinstance(data, dict):
            await self._send_error("INVALID_PAYLOAD", "Telemetry payload must be a JSON object.")
            return

        msg_type = data.get("type", "gps_ping")

        if msg_type == "ping":
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "pong",
                        "server_time": time.time(),
                        "route_number": self.route_number,
                    }
                )
            )
            return

        if msg_type == "stop_sharing":
            if self.state.broadcasters.pop(self.channel_name, None) is not None:
                payload = self.state.build_snapshot(time.time())
                await self.channel_layer.group_send(
                    self.group_name,
                    {"type": "bus_broadcast", "payload": payload},
                )
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "sharing_stopped",
                        "route_number": self.route_number,
                        "active_broadcasters": len(self.state.broadcasters),
                    }
                )
            )
            return

        if msg_type == "gps_ping":
            await self._handle_gps_ping(data)
            return

        await self._send_error("UNKNOWN_MESSAGE_TYPE", f"Unsupported message type: {msg_type}")

    async def _handle_gps_ping(self, data: dict[str, Any]) -> None:
        assert self.state is not None

        lat_raw = data.get("latitude")
        lng_raw = data.get("longitude")
        if not is_valid_coordinates(lat_raw, lng_raw):
            await self._send_error(
                "INVALID_COORDINATES",
                "Latitude/longitude coordinates are missing or out of range.",
            )
            return

        lat = float(lat_raw)
        lng = float(lng_raw)

        # Validate GPS accuracy (strictly reject > 150 meters)
        acc_raw = data.get("accuracy_meters")
        try:
            accuracy_meters = float(acc_raw)
        except (TypeError, ValueError):
            await self._send_error(
                "INVALID_ACCURACY",
                "GPS accuracy reading is missing. Waiting for a clearer satellite fix.",
            )
            return

        if not math.isfinite(accuracy_meters) or accuracy_meters < 0.0:
            await self._send_error(
                "INVALID_ACCURACY",
                "GPS accuracy value is invalid.",
            )
            return

        if accuracy_meters > MAX_ACCURACY_METERS:
            await self._send_error(
                "LOW_ACCURACY",
                f"Ignored weak GPS signal (±{accuracy_meters:.0f}m exceeds {MAX_ACCURACY_METERS:.0f}m limit).",
                code_category="rejected",
            )
            return

        # Parse optional timestamp (seconds or ms), falling back to server arrival time
        now = time.time()
        reported_speed: float | None = None
        if data.get("speed_kmph") is not None:
            try:
                spd_val = float(data["speed_kmph"])
            except (TypeError, ValueError):
                await self._send_error("INVALID_SPEED", "Reported speed value is invalid.")
                return
            if not math.isfinite(spd_val) or spd_val < 0.0:
                await self._send_error("INVALID_SPEED", "Reported speed must be non-negative.")
                return
            if spd_val > MAX_VALID_SPEED_KMPH:
                await self._send_error(
                    "SPEED_GLITCH",
                    f"Ignored GPS jump glitch (reported speed {spd_val:.1f} km/h > {MAX_VALID_SPEED_KMPH:.0f} km/h).",
                    code_category="rejected",
                )
                return
            reported_speed = spd_val

        # Parse optional heading
        heading: float | None = None
        if data.get("heading") is not None:
            try:
                hdg = float(data["heading"])
                if math.isfinite(hdg):
                    heading = hdg % 360.0
            except (TypeError, ValueError):
                heading = None

        # Calculate speed against this broadcaster's previous valid fix to catch jump glitches
        prev_fix = self.state.broadcasters.get(self.channel_name)
        calculated_speed: float | None = None
        if prev_fix is not None:
            calculated_speed = calculate_speed_kmph(
                prev_fix.lat,
                prev_fix.lng,
                prev_fix.received_at,
                lat,
                lng,
                now,
            )
            if calculated_speed is not None and calculated_speed > MAX_VALID_SPEED_KMPH:
                await self._send_error(
                    "SPEED_GLITCH",
                    f"Ignored GPS jump glitch (calculated speed {calculated_speed:.1f} km/h > {MAX_VALID_SPEED_KMPH:.0f} km/h).",
                    code_category="rejected",
                )
                return

            if heading is None:
                moved_km = haversine_km(prev_fix.lat, prev_fix.lng, lat, lng)
                if moved_km >= 0.005:  # >= 5m movement
                    heading = calculate_bearing(prev_fix.lat, prev_fix.lng, lat, lng)

        if reported_speed is not None:
            effective_speed = reported_speed
        elif calculated_speed is not None:
            effective_speed = calculated_speed
        else:
            effective_speed = 0.0

        effective_speed = min(MAX_VALID_SPEED_KMPH, max(0.0, effective_speed))

        # Store this broadcaster's validated fix
        self.state.broadcasters[self.channel_name] = BroadcasterFix(
            channel_name=self.channel_name,
            lat=lat,
            lng=lng,
            speed_kmph=effective_speed,
            heading=heading,
            accuracy_meters=accuracy_meters,
            received_at=now,
        )

        # Prune stale broadcasters (> 2 min) and old speed samples (> 5 min)
        self.state.prune_stale(now)

        # Average coordinates across all active broadcasters on the same route
        active_fixes = list(self.state.broadcasters.values())
        avg_lat, avg_lng = average_coordinates([(f.lat, f.lng) for f in active_fixes])
        avg_hdg = average_heading([f.heading for f in active_fixes if f.heading is not None])
        avg_acc = sum(f.accuracy_meters for f in active_fixes) / len(active_fixes)
        avg_instant_speed = sum(f.speed_kmph for f in active_fixes) / len(active_fixes)

        self.state.speed_samples.append((now, avg_instant_speed))
        self.state.prune_stale(now)

        self.state.last_ping_ts = now
        self.state.last_ping_iso = datetime.fromtimestamp(now, tz=dt_timezone.utc).isoformat()
        self.state.last_lat = avg_lat
        self.state.last_lng = avg_lng
        self.state.last_heading = avg_hdg
        self.state.last_accuracy = avg_acc
        self.state.last_instant_speed = avg_instant_speed
        self.state.marked_offline = False

        # Ensure stops cache stays reasonably fresh (reload every 60s)
        if (now - self.state.stops_loaded_at) > 60.0:
            db_data = await _fetch_route_and_recent_state(self.route_number)
            self.state.stops = db_data["stops"]
            self.state.stops_loaded_at = now

        # Broadcast IMMEDIATELY for millisecond latency
        payload = self.state.build_snapshot(now)
        await self.channel_layer.group_send(
            self.group_name,
            {"type": "bus_broadcast", "payload": payload},
        )

        # Persist validated averaged ping to DB after broadcasting
        try:
            await _persist_live_ping(
                route_number=self.route_number,
                lat=avg_lat,
                lng=avg_lng,
                speed_kmph=avg_instant_speed,
                heading=avg_hdg,
                accuracy_meters=avg_acc,
                timestamp_epoch=now,
            )
        except Exception:
            logger.exception("Failed to persist LiveBusPing for route %s", self.route_number)

    async def bus_broadcast(self, event: dict[str, Any]) -> None:
        """Forward a group telemetry broadcast to this WebSocket client."""
        await self.send(text_data=json.dumps(event["payload"]))

    async def _ensure_state_hydrated(self) -> None:
        assert self.state is not None
        now = time.time()
        if self.state.initialized_from_db and (now - self.state.stops_loaded_at) <= 60.0:
            return

        db_data = await _fetch_route_and_recent_state(self.route_number)
        self.state.stops = db_data["stops"]
        self.state.stops_loaded_at = now

        if not self.state.initialized_from_db:
            self.state.initialized_from_db = True
            if not self.state.speed_samples and db_data["recent_speeds"]:
                self.state.speed_samples.extend(db_data["recent_speeds"])
            latest = db_data["latest_ping"]
            if latest is not None and self.state.last_ping_ts is None:
                self.state.last_ping_ts = latest["timestamp"]
                self.state.last_ping_iso = latest["timestamp_iso"]
                self.state.last_lat = latest["lat"]
                self.state.last_lng = latest["lng"]
                self.state.last_heading = latest["heading"]
                self.state.last_accuracy = latest["accuracy_meters"]
                self.state.last_instant_speed = latest["speed_kmph"]
                self.state.marked_offline = (
                    (now - latest["timestamp"]) >= OFFLINE_TIMEOUT_SECONDS
                )

    def _ensure_watchdog_running(self) -> None:
        assert self.state is not None
        current_loop = asyncio.get_running_loop()
        task = self.state.watchdog_task
        if task is None or task.done() or self.state.watchdog_loop is not current_loop:
            self.state.watchdog_loop = current_loop
            self.state.watchdog_task = current_loop.create_task(
                _run_offline_watchdog(self.state)
            )

    async def _send_error(
        self,
        code: str,
        message: str,
        code_category: str = "error",
    ) -> None:
        await self.send(
            text_data=json.dumps(
                {
                    "type": "gps_rejected" if code_category == "rejected" else "error",
                    "code": code,
                    "message": message,
                }
            )
        )
