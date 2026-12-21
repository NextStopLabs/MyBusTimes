from django.core.management.base import BaseCommand

from tracking.latest_trip import restore_newest_trips


class Command(BaseCommand):
    help = (
        "Backfill: restore each vehicle's most recent archived trip to the "
        "live table. Repairs vehicles left with no live trips by earlier "
        "archiving runs (before archiving kept the most recent trip), so a "
        "vehicle page always shows at least its most recent trip instead of "
        "stale last-tracked info. Idempotent - vehicles that already have "
        "live trips are skipped, and the archive row is kept (the trip keeps "
        "its original trip_id, so a later re-archive refreshes the archive "
        "row instead of duplicating it)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count what would be restored without making changes.",
        )
        parser.add_argument(
            "--vehicle-ids",
            type=int,
            nargs="+",
            help="Only process specific vehicle IDs (default: all).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        vehicle_ids = options["vehicle_ids"]

        count = restore_newest_trips(dry_run=dry_run, vehicle_ids=vehicle_ids)

        scope = ""
        if vehicle_ids:
            scope = f" (scoped to {len(vehicle_ids)} vehicle ID(s))"
        if dry_run:
            self.stdout.write(
                f"{count:,} vehicle(s){scope} would have their most recent "
                f"trip restored."
            )
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Done. Restored the most recent trip for {count:,} "
                    f"vehicle(s){scope}."
                )
            )
