from django.core.management.base import BaseCommand
from django.utils import timezone

from tracking.latest_trip import pending_restores, restore_newest_trips


class Command(BaseCommand):
    help = (
        "Backfill: restore each vehicle's most recent archived trip to the "
        "live table. Repairs vehicles left with no live trips by earlier "
        "archiving runs (before archiving kept the most recent trip), so a "
        "vehicle page always shows at least its most recent trip instead of "
        "stale last-tracked info. Idempotent - vehicles that already have "
        "live trips are skipped, and the archive row is kept (the trip keeps "
        "its original trip_id, so a later re-archive refreshes the archive "
        "row instead of duplicating it). Logs every affected vehicle with "
        "the trip that would be restored."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log what would be restored without making changes.",
        )
        parser.add_argument(
            "--vehicle-ids",
            type=int,
            nargs="+",
            help="Only process specific vehicle IDs (default: all).",
        )
        parser.add_argument(
            "--list-limit",
            type=int,
            default=20,
            help=(
                "Max per-vehicle log lines to show when scanning all "
                "vehicles (default: 20). Vehicles targeted via "
                "--vehicle-ids are always listed in full."
            ),
        )

    def _log_line(self, row):
        (
            vehicle_id, fleet_number, reg, operator_name,
            original_trip_id, trip_display_id, trip_route_num, trip_start_at,
        ) = row
        if fleet_number and reg:
            vehicle_label = f"{fleet_number} - {reg}"
        elif reg:
            vehicle_label = reg
        else:
            vehicle_label = f"#{vehicle_id}"
        if trip_start_at is not None:
            try:
                when = timezone.localtime(trip_start_at).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError):
                when = trip_start_at.isoformat()
        else:
            when = "no start time"
        line = (
            f"  would restore vehicle {vehicle_id} ({vehicle_label})"
            + (f" [{operator_name}]" if operator_name else "")
            + f": trip {original_trip_id}"
            + (f" (display {trip_display_id})" if trip_display_id else "")
            + (f", route {trip_route_num}" if trip_route_num else "")
            + f", {when}"
        )
        self.stdout.write(line)

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        vehicle_ids = options["vehicle_ids"]
        list_limit = options["list_limit"]

        # Vehicles targeted via --vehicle-ids are always listed in full.
        preview_limit = None if vehicle_ids else list_limit

        total = restore_newest_trips(dry_run=True, vehicle_ids=vehicle_ids)
        scope = ""
        if vehicle_ids:
            scope = f" (scoped to {len(vehicle_ids)} vehicle ID(s))"
        verb = "would have their most recent trip restored" if dry_run else (
            "have their most recent trip missing - restoring"
        )
        self.stdout.write(
            f"{total:,} vehicle(s){scope} {verb}."
        )

        rows = pending_restores(vehicle_ids=vehicle_ids, limit=preview_limit)
        for row in rows:
            self._log_line(row)
        hidden = total - len(rows)
        if hidden > 0:
            self.stdout.write(
                f"  ... and {hidden:,} more not shown "
                f"(use --list-limit or --vehicle-ids)."
            )

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
            return

        restored = restore_newest_trips(dry_run=False, vehicle_ids=vehicle_ids)
        self.stdout.write(
            self.style.SUCCESS(
                f"Done. Restored the most recent trip for {restored:,} "
                f"vehicle(s){scope}."
            )
        )
