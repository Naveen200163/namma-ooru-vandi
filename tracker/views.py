"""Views for Namma Ooru Vandi web app, API metadata, search, and PWA assets."""

from pathlib import Path

from django.conf import settings
from django.db.models import Case, Count, IntegerField, Value, When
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
    Return configured BusRoute metadata, ordered stops, and IST scheduled estimate.

    Never returns a dead-end 404 for valid route codes: unknown numbers are
    auto-registered as unverified community routes (`is_verified=False`) so
    live crowdsourced GPS sharing works immediately.
    """
    normalized = normalize_route_number(route_number)
    if not normalized:
        return JsonResponse({"error": "Invalid route number."}, status=400)

    route = (
        BusRoute.objects.filter(route_number__iexact=normalized)
        .prefetch_related("stops")
        .first()
    )

    community_created = False
    if route is None:
        route, community_created = BusRoute.objects.get_or_create(
            route_number=normalized,
            defaults={
                "is_active": True,
                "is_verified": False,
                "source": "community",
            },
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

    has_timetable = len(stops) > 0
    scheduled_estimate = (
        compute_scheduled_estimate(
            route_number=route.route_number,
            stops=stops,
            first_bus_time=route.first_bus_time,
            last_bus_time=route.last_bus_time,
            frequency_mins=route.frequency_mins,
            avg_trip_duration_mins=route.avg_trip_duration_mins,
        )
        if has_timetable
        else None
    )

    notice = None
    if not has_timetable:
        notice = (
            f"Timetable not yet loaded for {route.route_number}. "
            "Live GPS tracking is active — share location if you're on this bus!"
        )

    return JsonResponse(
        {
            "route_number": route.route_number,
            "origin": route.origin,
            "destination": route.destination,
            "is_active": route.is_active,
            "is_verified": route.is_verified,
            "source": route.source,
            "exists": True,
            "community_created": community_created,
            "has_timetable": has_timetable,
            "notice": notice,
            "first_bus_time": route.first_bus_time.strftime("%H:%M") if has_timetable else None,
            "last_bus_time": route.last_bus_time.strftime("%H:%M") if has_timetable else None,
            "frequency_mins": route.frequency_mins if has_timetable else None,
            "avg_trip_duration_mins": route.avg_trip_duration_mins if has_timetable else None,
            "stops": stops,
            "scheduled_estimate": scheduled_estimate,
        }
    )


def route_search(request: HttpRequest) -> JsonResponse:
    """
    Fast case-insensitive autocomplete endpoint (`/api/routes/search/?q=`).

    Prioritizes prefix matches (`21` -> `21G`) before substring matches
    (`70` -> `M70`, `570`).
    """
    query = normalize_route_number(request.GET.get("q", ""))
    qs = BusRoute.objects.filter(is_active=True).annotate(stop_count=Count("stops"))

    if query:
        qs = (
            qs.filter(route_number__icontains=query)
            .annotate(
                match_rank=Case(
                    When(route_number__iexact=query, then=Value(0)),
                    When(route_number__istartswith=query, then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                )
            )
            .order_by("match_rank", "-is_verified", "route_number")
        )
    else:
        qs = qs.order_by("-is_verified", "route_number")

    routes = [
        {
            "route_number": r.route_number,
            "origin": r.origin,
            "destination": r.destination,
            "is_verified": r.is_verified,
            "source": r.source,
            "stop_count": r.stop_count,
            "frequency_mins": r.frequency_mins,
        }
        for r in qs[:15]
    ]
    return JsonResponse({"query": query, "routes": routes})


def route_list(request: HttpRequest) -> JsonResponse:
    """Return list of configured active BusRoute entries for autocomplete."""
    return route_search(request)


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
