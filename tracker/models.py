"""Database models for real-time crowdsourced public bus tracking."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class BusRoute(models.Model):
    """Represents a public bus route (e.g., 70V, 21G, M70)."""

    route_number = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Normalized uppercase route number (e.g., 70V, 21G, M70).",
    )
    origin = models.CharField(max_length=120, blank=True, default="")
    destination = models.CharField(max_length=120, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["route_number"]
        verbose_name = "Bus Route"
        verbose_name_plural = "Bus Routes"

    def save(self, *args, **kwargs):
        self.route_number = (self.route_number or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.origin and self.destination:
            return f"{self.route_number} ({self.origin} → {self.destination})"
        return self.route_number


class BusStop(models.Model):
    """An ordered stop belonging to a BusRoute."""

    route = models.ForeignKey(
        BusRoute,
        on_delete=models.CASCADE,
        related_name="stops",
    )
    name = models.CharField(max_length=160)
    latitude = models.FloatField(
        validators=[MinValueValidator(-90.0), MaxValueValidator(90.0)],
    )
    longitude = models.FloatField(
        validators=[MinValueValidator(-180.0), MaxValueValidator(180.0)],
    )
    sequence_order = models.PositiveIntegerField(
        help_text="Stop order along the route starting from 1.",
    )

    class Meta:
        ordering = ["route", "sequence_order"]
        constraints = [
            models.UniqueConstraint(
                fields=["route", "sequence_order"],
                name="unique_stop_sequence_per_route",
            ),
        ]
        verbose_name = "Bus Stop"
        verbose_name_plural = "Bus Stops"

    def __str__(self) -> str:
        return f"{self.route.route_number} #{self.sequence_order} - {self.name}"


class LiveBusPing(models.Model):
    """Validated real-device GPS telemetry ping for a bus route."""

    route = models.ForeignKey(
        BusRoute,
        on_delete=models.CASCADE,
        related_name="pings",
    )
    latitude = models.FloatField(
        validators=[MinValueValidator(-90.0), MaxValueValidator(90.0)],
    )
    longitude = models.FloatField(
        validators=[MinValueValidator(-180.0), MaxValueValidator(180.0)],
    )
    speed_kmph = models.FloatField(default=0.0)
    heading = models.FloatField(null=True, blank=True)
    accuracy_meters = models.FloatField()
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [
            models.Index(fields=["route", "-timestamp"], name="idx_ping_route_ts"),
        ]
        verbose_name = "Live Bus Ping"
        verbose_name_plural = "Live Bus Pings"

    def __str__(self) -> str:
        return (
            f"{self.route.route_number} @ ({self.latitude:.5f}, {self.longitude:.5f}) "
            f"{self.speed_kmph:.1f} km/h [{self.timestamp:%H:%M:%S}]"
        )
