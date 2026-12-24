"""Django admin configuration for Namma Ooru Vandi."""

from django.contrib import admin

from .models import BusRoute, BusStop, LiveBusPing


class BusStopInline(admin.TabularInline):
    model = BusStop
    extra = 1
    fields = ("sequence_order", "name", "latitude", "longitude")
    ordering = ("sequence_order",)


@admin.register(BusRoute)
class BusRouteAdmin(admin.ModelAdmin):
    list_display = (
        "route_number",
        "origin",
        "destination",
        "first_bus_time",
        "last_bus_time",
        "frequency_mins",
        "avg_trip_duration_mins",
        "is_active",
        "stop_count",
        "updated_at",
    )
    list_filter = ("is_active",)
    search_fields = ("route_number", "origin", "destination")
    inlines = [BusStopInline]

    @admin.display(description="Stops")
    def stop_count(self, obj: BusRoute) -> int:
        return obj.stops.count()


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
