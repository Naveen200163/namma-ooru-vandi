"""
Management command to seed real Chennai MTC bus routes, ordered stops, and timetables.

Usage:
    python manage.py seed_routes

Safe to run repeatedly (idempotent update_or_create).
"""

from datetime import time as dt_time

from django.core.management.base import BaseCommand
from django.db import transaction

from tracker.models import BusRoute, BusStop

MTC_ROUTES = [
    {
        "route_number": "70V",
        "origin": "Koyambedu / CMBT",
        "destination": "Vandalur Zoo",
        "first_bus_time": dt_time(5, 0),
        "last_bus_time": dt_time(22, 30),
        "frequency_mins": 15,
        "avg_trip_duration_mins": 95,
        "stops": [
            ("Koyambedu / CMBT", 13.0694, 80.2059),
            ("Arumbakkam", 13.0623, 80.2116),
            ("Vadapalani", 13.0500, 80.2121),
            ("Ashok Pillar", 13.0373, 80.2123),
            ("Ekkatuthangal", 13.0219, 80.2053),
            ("Guindy", 13.0067, 80.2206),
            ("St. Thomas Mount", 13.0012, 80.1945),
            ("Chennai Airport", 12.9822, 80.1636),
            ("Pallavaram", 12.9675, 80.1491),
            ("Chromepet", 12.9516, 80.1462),
            ("Tambaram", 12.9255, 80.1180),
            ("Perungalathur", 12.9056, 80.0956),
            ("Vandalur Zoo", 12.8794, 80.0819),
        ],
    },
    {
        "route_number": "21G",
        "origin": "Broadway",
        "destination": "Tambaram",
        "first_bus_time": dt_time(5, 0),
        "last_bus_time": dt_time(22, 30),
        "frequency_mins": 15,
        "avg_trip_duration_mins": 85,
        "stops": [
            ("Broadway", 13.0891, 80.2862),
            ("Chennai Central", 13.0827, 80.2750),
            ("LIC (Anna Salai)", 13.0650, 80.2640),
            ("Thousand Lights", 13.0587, 80.2564),
            ("Teynampet", 13.0418, 80.2496),
            ("Nandanam", 13.0310, 80.2400),
            ("Saidapet", 13.0213, 80.2231),
            ("Little Mount", 13.0145, 80.2248),
            ("Guindy", 13.0067, 80.2206),
            ("Meenambakkam", 12.9877, 80.1753),
            ("Pallavaram", 12.9675, 80.1491),
            ("Chromepet", 12.9516, 80.1462),
            ("Tambaram", 12.9255, 80.1180),
        ],
    },
    {
        "route_number": "M70",
        "origin": "CMBT",
        "destination": "Thiruvanmiyur",
        "first_bus_time": dt_time(5, 15),
        "last_bus_time": dt_time(22, 30),
        "frequency_mins": 15,
        "avg_trip_duration_mins": 55,
        "stops": [
            ("CMBT", 13.0694, 80.2059),
            ("Arumbakkam", 13.0623, 80.2116),
            ("Vadapalani", 13.0500, 80.2121),
            ("Ashok Pillar", 13.0373, 80.2123),
            ("Ekkatuthangal", 13.0219, 80.2053),
            ("Guindy", 13.0067, 80.2206),
            ("Velachery Checkpost", 12.9990, 80.2185),
            ("Velachery", 12.9815, 80.2180),
            ("Taramani", 12.9863, 80.2432),
            ("SRP Tools", 12.9811, 80.2468),
            ("Thiruvanmiyur", 12.9830, 80.2594),
        ],
    },
    {
        "route_number": "27B",
        "origin": "CMBT",
        "destination": "Anna Square",
        "first_bus_time": dt_time(5, 0),
        "last_bus_time": dt_time(22, 15),
        "frequency_mins": 15,
        "avg_trip_duration_mins": 45,
        "stops": [
            ("CMBT", 13.0694, 80.2059),
            ("Arumbakkam", 13.0623, 80.2116),
            ("Aminjikarai", 13.0736, 80.2216),
            ("Chetpet", 13.0715, 80.2417),
            ("Egmore", 13.0732, 80.2609),
            ("Pudupet", 13.0684, 80.2692),
            ("Triplicane", 13.0588, 80.2757),
            ("Anna Square", 13.0625, 80.2837),
        ],
    },
    {
        "route_number": "18A",
        "origin": "Broadway",
        "destination": "Tambaram",
        "first_bus_time": dt_time(5, 0),
        "last_bus_time": dt_time(22, 30),
        "frequency_mins": 12,
        "avg_trip_duration_mins": 80,
        "stops": [
            ("Broadway", 13.0891, 80.2862),
            ("Chintadripet", 13.0730, 80.2712),
            ("Thousand Lights", 13.0587, 80.2564),
            ("Teynampet", 13.0418, 80.2496),
            ("Saidapet", 13.0213, 80.2231),
            ("Guindy", 13.0067, 80.2206),
            ("Alandur", 13.0005, 80.2007),
            ("Chennai Airport", 12.9822, 80.1636),
            ("Pallavaram", 12.9675, 80.1491),
            ("Chromepet", 12.9516, 80.1462),
            ("Tambaram Sanatorium", 12.9377, 80.1312),
            ("Tambaram", 12.9255, 80.1180),
        ],
    },
    {
        "route_number": "570",
        "origin": "CMBT",
        "destination": "Kelambakkam",
        "first_bus_time": dt_time(5, 0),
        "last_bus_time": dt_time(22, 30),
        "frequency_mins": 15,
        "avg_trip_duration_mins": 100,
        "stops": [
            ("CMBT", 13.0694, 80.2059),
            ("Arumbakkam", 13.0623, 80.2116),
            ("Vadapalani", 13.0500, 80.2121),
            ("Ashok Pillar", 13.0373, 80.2123),
            ("Guindy", 13.0067, 80.2206),
            ("Velachery", 12.9815, 80.2180),
            ("Thoraipakkam", 12.9416, 80.2361),
            ("Sholinganallur", 12.9010, 80.2279),
            ("Navalur", 12.8459, 80.2265),
            ("Siruseri IT Park", 12.8256, 80.2204),
            ("Kelambakkam", 12.7850, 80.2205),
        ],
    },
]


class Command(BaseCommand):
    help = "Seed real Chennai MTC bus routes, ordered stops, and timetable metadata."

    @transaction.atomic
    def handle(self, *args, **options):
        route_count = 0
        stop_count = 0

        for spec in MTC_ROUTES:
            route, created = BusRoute.objects.update_or_create(
                route_number=spec["route_number"],
                defaults={
                    "origin": spec["origin"],
                    "destination": spec["destination"],
                    "first_bus_time": spec["first_bus_time"],
                    "last_bus_time": spec["last_bus_time"],
                    "frequency_mins": spec["frequency_mins"],
                    "avg_trip_duration_mins": spec["avg_trip_duration_mins"],
                    "is_active": True,
                    "is_verified": True,
                    "source": "seed",
                },
            )
            route_count += 1

            desired_sequences = set()
            for seq, (name, lat, lng) in enumerate(spec["stops"], start=1):
                desired_sequences.add(seq)
                BusStop.objects.update_or_create(
                    route=route,
                    sequence_order=seq,
                    defaults={
                        "name": name,
                        "latitude": lat,
                        "longitude": lng,
                    },
                )
                stop_count += 1

            # Remove stale trailing stops if a seeded route was shortened
            route.stops.exclude(sequence_order__in=desired_sequences).delete()

            action = "Created" if created else "Updated"
            self.stdout.write(
                f"  {action} {route.route_number}: {route.origin} <-> {route.destination} "
                f"({len(spec['stops'])} stops, every {route.frequency_mins} min)"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {route_count} Chennai MTC routes and {stop_count} stops successfully."
            )
        )
