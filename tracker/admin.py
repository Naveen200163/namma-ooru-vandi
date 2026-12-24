"""Production Django admin configuration for Namma Ooru Vandi."""

import csv
import io

from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse

from .importers import import_csv_stream, import_gtfs_zip_stream
from .models import BusRoute, BusStop, LiveBusPing


class BusStopInline(admin.TabularInline):
    model = BusStop
    extra = 1
    fields = ("sequence_order", "name", "latitude", "longitude")
    ordering = ("sequence_order",)


@admin.register(BusRoute)
class BusRouteAdmin(admin.ModelAdmin):
    change_list_template = "admin/tracker/busroute/change_list.html"

    list_display = (
        "route_number",
        "origin",
        "destination",
        "is_verified",
        "source",
        "first_bus_time",
        "last_bus_time",
        "frequency_mins",
        "avg_trip_duration_mins",
        "is_active",
        "stop_count",
        "updated_at",
    )
    list_filter = ("is_active", "is_verified", "source")
    search_fields = ("route_number", "origin", "destination")
    list_editable = ("is_active", "is_verified")
    actions = ["mark_routes_verified", "export_routes_csv"]
    inlines = [BusStopInline]

    @admin.display(description="Stops")
    def stop_count(self, obj: BusRoute) -> int:
        return obj.stops.count()

    @admin.action(description="Mark selected routes as verified")
    def mark_routes_verified(self, request: HttpRequest, queryset) -> None:
        updated = queryset.update(is_verified=True)
        self.message_user(request, f"Marked {updated} route(s) as verified.", messages.SUCCESS)

    @admin.action(description="Export selected routes & stops as CSV")
    def export_routes_csv(self, request: HttpRequest, queryset) -> HttpResponse:
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="namma_vandi_routes.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "route_number",
                "origin",
                "destination",
                "stop_name",
                "latitude",
                "longitude",
                "sequence_order",
                "first_bus_time",
                "last_bus_time",
                "frequency_mins",
                "avg_trip_duration_mins",
            ]
        )
        for route in queryset.prefetch_related("stops").order_by("route_number"):
            stops = list(route.stops.all().order_by("sequence_order"))
            if not stops:
                writer.writerow(
                    [
                        route.route_number,
                        route.origin,
                        route.destination,
                        "",
                        "",
                        "",
                        "",
                        route.first_bus_time.strftime("%H:%M"),
                        route.last_bus_time.strftime("%H:%M"),
                        route.frequency_mins,
                        route.avg_trip_duration_mins,
                    ]
                )
            else:
                for stop in stops:
                    writer.writerow(
                        [
                            route.route_number,
                            route.origin,
                            route.destination,
                            stop.name,
                            stop.latitude,
                            stop.longitude,
                            stop.sequence_order,
                            route.first_bus_time.strftime("%H:%M"),
                            route.last_bus_time.strftime("%H:%M"),
                            route.frequency_mins,
                            route.avg_trip_duration_mins,
                        ]
                    )
        return response

    def get_urls(self):
        custom_urls = [
            path(
                "import/",
                self.admin_site.admin_view(self.import_routes_view),
                name="tracker_busroute_import",
            ),
        ]
        return custom_urls + super().get_urls()

    def import_routes_view(self, request: HttpRequest) -> HttpResponse:
        if request.method == "POST":
            upload = request.FILES.get("data_file")
            clear_old = bool(request.POST.get("clear_old"))
            if upload is None:
                messages.error(request, "Please choose a GTFS .zip archive or CSV file to upload.")
            else:
                filename = upload.name.lower()
                try:
                    if filename.endswith(".zip"):
                        summary = import_gtfs_zip_stream(upload.file, clear_old=clear_old)
                    elif filename.endswith(".csv"):
                        text_stream = io.TextIOWrapper(upload.file, encoding="utf-8-sig", newline="")
                        summary = import_csv_stream(text_stream, clear_old=clear_old)
                    else:
                        raise ValueError("Unsupported file type. Upload a .zip (GTFS) or .csv file.")

                    msg = (
                        f"Imported successfully — routes added: {summary.routes_added}, "
                        f"updated: {summary.routes_updated}; "
                        f"stops added: {summary.stops_added}, updated: {summary.stops_updated}."
                    )
                    if clear_old:
                        msg = f"Cleared {summary.routes_cleared} old routes. " + msg
                    messages.success(request, msg)
                    return redirect(reverse("admin:tracker_busroute_changelist"))
                except Exception as exc:
                    messages.error(request, f"Import failed: {exc}")

        context = {
            **self.admin_site.each_context(request),
            "title": "Import GTFS / CSV Transit Data",
            "opts": self.model._meta,
        }
        return render(request, "admin/tracker/import_routes.html", context)


@admin.register(BusStop)
class BusStopAdmin(admin.ModelAdmin):
    list_display = ("route", "sequence_order", "name", "latitude", "longitude")
    list_filter = ("route",)
    search_fields = ("name", "route__route_number")
    ordering = ("route__route_number", "sequence_order")


@admin.register(LiveBusPing)
class LiveBusPingAdmin(admin.ModelAdmin):
    list_display = (
        "route",
        "latitude",
        "longitude",
        "speed_kmph",
        "heading",
        "accuracy_meters",
        "timestamp",
    )
    list_filter = ("route",)
    search_fields = ("route__route_number",)
    readonly_fields = ("timestamp",)
    date_hierarchy = "timestamp"
