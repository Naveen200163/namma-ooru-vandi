"""Views for Namma Ooru Vandi web app, API metadata, and PWA assets."""

from pathlib import Path

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import cache_control

from .models import BusRoute
from .utils import compute_scheduled_estimate, normalize_route_number

QUICK_ROUTE_CHIPS = ["70V", "21G", "M70", "27B", "570", "18A"]


def index(request: HttpRequest) -> HttpResponse:
    """Render the mobile-first PWA bus tracking interface."""
    return render(
        request,
        "tracker/index.html",
        {
            "app_name": "Namma Ooru Vandi",
            "short_name": "NammaVandi",
            "chennai_lat": 13.0827,
            "chennai_lng": 80.2707,
            "quick_routes": QUICK_ROUTE_CHIPS,
        },
    )


def route_info(request: HttpRequest, route_number: str) -> JsonResponse:
    """
    Return configured BusRoute metadata, ordered stops, and the current
    IST scheduled timetable fallback estimate (case-insensitive).
    """
    normalized = normalize_route_number(route_number)
    if not normalized:
        return JsonResponse({"error": "Invalid route number."}, status=400)

    route = BusRoute.objects.filter(route_number__iexact=normalized).prefetch_related("stops").first()
    if route is None:
        return JsonResponse(
            {
                "route_number": normalized,
                "origin": "",
                "destination": "",
                "is_active": True,
                "exists": False,
                "first_bus_time": None,
                "last_bus_time": None,
                "frequency_mins": None,
                "avg_trip_duration_mins": None,
                "stops": [],
                "scheduled_estimate": None,
            }
        )

    stops = [
        {
            "name": stop.name,
            "latitude": stop.latitude,
            "longitude": stop.longitude,
            "sequence_order": stop.sequence_order,
        }
        for stop in route.stops.all().order_by("sequence_order")
    ]

    scheduled_estimate = compute_scheduled_estimate(
        route_number=route.route_number,
        stops=stops,
        first_bus_time=route.first_bus_time,
        last_bus_time=route.last_bus_time,
        frequency_mins=route.frequency_mins,
        avg_trip_duration_mins=route.avg_trip_duration_mins,
    )

    return JsonResponse(
        {
            "route_number": route.route_number,
            "origin": route.origin,
            "destination": route.destination,
            "is_active": route.is_active,
            "exists": True,
            "first_bus_time": route.first_bus_time.strftime("%H:%M"),
            "last_bus_time": route.last_bus_time.strftime("%H:%M"),
            "frequency_mins": route.frequency_mins,
            "avg_trip_duration_mins": route.avg_trip_duration_mins,
            "stops": stops,
            "scheduled_estimate": scheduled_estimate,
        }
    )


def route_list(request: HttpRequest) -> JsonResponse:
    """Return list of configured active BusRoute entries for search autocomplete."""
    query = normalize_route_number(request.GET.get("q", ""))
    qs = BusRoute.objects.filter(is_active=True)
    if query:
        qs = qs.filter(route_number__icontains=query)
    routes = list(
        qs.order_by("route_number").values(
            "route_number",
            "origin",
            "destination",
            "frequency_mins",
            "avg_trip_duration_mins",
        )[:25]
    )
    return JsonResponse({"routes": routes})


def health_check(request: HttpRequest) -> JsonResponse:
    """Lightweight health check endpoint for Render/Railway."""
    return JsonResponse({"status": "ok", "app": "Namma Ooru Vandi"})


def _read_static_file(filename: str) -> bytes | None:
    path = Path(settings.BASE_DIR) / "static" / filename
    if not path.is_file():
        return None
    return path.read_bytes()


@cache_control(public=True, max_age=3600)
def manifest_json(request: HttpRequest) -> HttpResponse:
    """Serve the Web App Manifest from root scope with proper MIME type."""
    content = _read_static_file("manifest.json")
    if content is None:
        return JsonResponse({"error": "manifest.json not found"}, status=404)
    return HttpResponse(content, content_type="application/manifest+json")


@cache_control(no_cache=True)
def service_worker(request: HttpRequest) -> HttpResponse:
    """Serve the PWA Service Worker from root scope so it can control all routes."""
    content = _read_static_file("sw.js")
    if content is None:
        return HttpResponse("// service worker missing", content_type="application/javascript", status=404)
    response = HttpResponse(content, content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response
