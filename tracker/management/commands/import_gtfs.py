"""
Universal GTFS zip/directory & CSV bulk importer for Namma Ooru Vandi.

Examples:
    python manage.py import_gtfs path/to/chennai_gtfs.zip
    python manage.py import_gtfs path/to/gtfs_folder/
    python manage.py import_gtfs path/to/routes.csv
    python manage.py import_gtfs path/to/routes.csv --clear-old
"""

from django.core.management.base import BaseCommand, CommandError

from tracker.importers import import_from_path


class Command(BaseCommand):
    help = (
        "Bulk-import bus routes, ordered stops, and schedules from a GTFS "
        "zip/directory or a CSV file (route_number,origin,destination,stop_name,"
        "latitude,longitude,sequence_order)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "path",
            type=str,
            help="Path to a GTFS .zip archive, GTFS directory, or .csv file.",
        )
        parser.add_argument(
            "--format",
            dest="file_format",
            choices=["auto", "gtfs", "csv"],
            default="auto",
            help="Force input format (defaults to auto-detection by extension/type).",
        )
        parser.add_argument(
            "--clear-old",
            action="store_true",
            help="Delete existing routes and stops inside the transaction before importing.",
        )

    def handle(self, *args, **options):
        target_path = options["path"]
        file_format = options["file_format"]
        clear_old = options["clear_old"]

        self.stdout.write(
            f"Importing transit data from '{target_path}' (format={file_format}, clear_old={clear_old})..."
        )

        try:
            summary = import_from_path(
                target_path,
                file_format=file_format,
                clear_old=clear_old,
            )
        except Exception as exc:
            raise CommandError(f"Import failed: {exc}") from exc

        for warning in summary.warnings:
            self.stdout.write(self.style.WARNING(f"Warning: {warning}"))

        if clear_old:
            self.stdout.write(f"  Cleared old routes: {summary.routes_cleared}")
        self.stdout.write(
            self.style.SUCCESS(
                "Import complete — "
                f"routes added: {summary.routes_added}, "
                f"routes updated: {summary.routes_updated}, "
                f"stops added: {summary.stops_added}, "
                f"stops updated: {summary.stops_updated}."
            )
        )
