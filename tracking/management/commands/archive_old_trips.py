from django.core.management.base import BaseCommand
from django.utils import timezone
from django.db import transaction, connection
from django.db.models import Q
from tracking.latest_trip import restore_newest_trips
from tracking.models import Trip, TripArchive, Tracking
from datetime import timedelta


class Command(BaseCommand):
    help = (
        "Archive trips older than the specified age to TripArchive. "
        "Every vehicle always keeps its most recent trip: after archiving, "
        "any vehicle left with no live trips gets its newest archived trip "
        "restored into the live table, so a vehicle page never falls back "
        "to stale last-tracked info. Disable with --skip-restore."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=7,
            help="Archive trips older than this many days (default: 7)",
        )
        parser.add_argument(
            "--from-date",
            type=str,
            help="Start date (YYYY-MM-DD). Defaults to oldest trip found.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=10000,
            help="Rows per bulk operation (default: 10000)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Skip actual archiving, just show what would be done",
        )
        parser.add_argument(
            "--skip-restore",
            action="store_true",
            help=(
                "Do not restore each vehicle's most recent trip to the live "
                "table after archiving."
            ),
        )

    def _old_enough_filter(self, cutoff):
        return Q(trip_end_at__lt=cutoff) | Q(
            trip_end_at__isnull=True, trip_updated_at__lt=cutoff
        )

    def _archive_chunk(self, trip_ids):
        self.stdout.write(
            f"  Archiving {len(trip_ids)} trip(s) (IDs {min(trip_ids)}-{max(trip_ids)}) ...",
            ending=" ",
        )
        self.stdout.flush()

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE tracking_tracking SET tracking_trip_id = NULL WHERE tracking_trip_id = ANY(%s)",
                    [list(trip_ids)],
                )
                # ActiveTrip is a computed cache with a hard FK to Trip.
                # Raw SQL bypasses Django's CASCADE, so stale ActiveTrip rows
                # for old trips must be deleted explicitly before the Trip
                # rows can be removed.
                cursor.execute(
                    "DELETE FROM tracking_activetrip WHERE trip_id = ANY(%s)",
                    [list(trip_ids)],
                )
                # Belt-and-braces: clear fleet.current_trip references explicitly
                # instead of relying on the DB-level ON DELETE SET NULL.
                cursor.execute(
                    "UPDATE fleet_fleet SET current_trip_id = NULL WHERE current_trip_id = ANY(%s)",
                    [list(trip_ids)],
                )
                # A trip restored to the live table by _restore_newest_trips
                # already has an archive row keyed by its trip_id. Refresh
                # that row so edits made while the trip was live are kept,
                # and it never lands in the archive twice.
                cursor.execute(
                    """
                    UPDATE tracking_triparchive a
                    SET trip_display_id = t.trip_display_id,
                        trip_vehicle_id = t.trip_vehicle_id,
                        trip_route_id = t.trip_route_id,
                        trip_route_num = t.trip_route_num,
                        trip_driver_id = t.trip_driver_id,
                        trip_start_location = t.trip_start_location,
                        trip_end_location = t.trip_end_location,
                        trip_start_at = t.trip_start_at,
                        trip_end_at = t.trip_end_at,
                        trip_updated_at = t.trip_updated_at,
                        trip_ended = t.trip_ended,
                        trip_missed = t.trip_missed,
                        trip_inbound = t.trip_inbound,
                        trip_board_id = t.trip_board_id,
                        archived_at = NOW()
                    FROM tracking_trip t
                    WHERE t.trip_id = a.original_trip_id
                      AND t.trip_id = ANY(%s)
                    """,
                    [list(trip_ids)],
                )
                cursor.execute(
                    """
                    INSERT INTO tracking_triparchive (
                        original_trip_id, trip_display_id, trip_vehicle_id, trip_route_id,
                        trip_route_num, trip_driver_id, trip_start_location, trip_end_location,
                        trip_start_at, trip_end_at, trip_updated_at, trip_ended, trip_missed,
                        trip_inbound, trip_board_id, archived_at
                    )
                    SELECT
                        trip_id, trip_display_id, trip_vehicle_id, trip_route_id,
                        trip_route_num, trip_driver_id, trip_start_location, trip_end_location,
                        trip_start_at, trip_end_at, trip_updated_at, trip_ended, trip_missed,
                        trip_inbound, trip_board_id, NOW()
                    FROM tracking_trip
                    WHERE trip_id = ANY(%s)
                      AND NOT EXISTS (
                          SELECT 1 FROM tracking_triparchive a2
                          WHERE a2.original_trip_id = tracking_trip.trip_id
                      )
                    """,
                    [list(trip_ids)],
                )
                cursor.execute(
                    "DELETE FROM tracking_trip WHERE trip_id = ANY(%s)",
                    [list(trip_ids)],
                )

        self.stdout.write("✓")

    def _restore_newest_trips(self, dry_run):
        """Leave every vehicle its most recent trip.

        Thin wrapper around ``tracking.latest_trip.restore_newest_trips``
        (see that module for the rationale). Returns the number of trips
        restored.
        """
        restored = restore_newest_trips(dry_run=dry_run)
        if dry_run:
            self.stdout.write(
                f"  Would restore the most recent trip for {restored:,} vehicle(s)."
            )
        else:
            self.stdout.write(
                f"  Restored the most recent trip for {restored:,} vehicle(s)."
            )
        return restored

    def _persist_last_trip_info(self, vehicle_ids, batch_size=5000):
        if not vehicle_ids:
            return
        self.stdout.write("  Persisting last trip info on vehicles ...", ending=" ")
        self.stdout.flush()

        vehicle_ids = list(vehicle_ids)

        # Only touch vehicles that no longer have ANY live (unarchived) trips.
        # If a vehicle still has trips left in tracking_trip, those are by
        # definition newer than anything we just archived (we only archive
        # trips older than the cutoff), so the archive is not yet the source
        # of truth for that vehicle's last-trip info.
        vehicles_still_with_trips = set()
        for i in range(0, len(vehicle_ids), batch_size):
            chunk = vehicle_ids[i : i + batch_size]
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT DISTINCT trip_vehicle_id FROM tracking_trip WHERE trip_vehicle_id = ANY(%s)",
                    [chunk],
                )
                vehicles_still_with_trips.update(
                    row[0] for row in cursor.fetchall()
                )

        eligible_vehicle_ids = [
            vid for vid in vehicle_ids if vid not in vehicles_still_with_trips
        ]

        if not eligible_vehicle_ids:
            self.stdout.write("updated 0 vehicle(s) (all still have live trips)")
            return

        total_updated = 0
        for i in range(0, len(eligible_vehicle_ids), batch_size):
            chunk = eligible_vehicle_ids[i : i + batch_size]
            updates = []
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT DISTINCT ON (trip_vehicle_id)
                        trip_vehicle_id, trip_start_at, trip_route_num
                    FROM tracking_triparchive
                    WHERE trip_vehicle_id = ANY(%s)
                    AND trip_missed = FALSE
                    ORDER BY trip_vehicle_id, trip_start_at DESC
                    """,
                    [chunk],
                )
                for row in cursor.fetchall():
                    vehicle_id, trip_start_at, trip_route_num = row
                    dt_str = trip_start_at.isoformat() if hasattr(trip_start_at, 'isoformat') else str(trip_start_at) if trip_start_at else None
                    updates.append((dt_str, trip_route_num or '', vehicle_id))
            if updates:
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "UPDATE fleet_fleet SET last_trip_datetime = %s, last_trip_route_num = %s WHERE id = %s",
                        updates,
                    )
            total_updated += len(updates)
            done = i + len(chunk)
            self.stdout.write(
                f"  {done}/{len(eligible_vehicle_ids)} vehicles checked, "
                f"{total_updated} updated"
            )
        self.stdout.write(f"updated {total_updated} vehicle(s)")
        
    def _collect_vehicle_ids(self, trip_ids):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT trip_vehicle_id FROM tracking_trip WHERE trip_id = ANY(%s)",
                [list(trip_ids)],
            )
            return [row[0] for row in cursor.fetchall()]

    def _process_queryset(self, qs, chunk_size):
        total = qs.count()
        processed = 0
        last_id = 0
        all_vehicle_ids = set()
        while True:
            trip_ids = list(
                qs.filter(trip_id__gt=last_id)
                .order_by("trip_id")
                .values_list("trip_id", flat=True)[:chunk_size]
            )
            if not trip_ids:
                break
            last_id = trip_ids[-1]
            all_vehicle_ids.update(self._collect_vehicle_ids(trip_ids))
            self._archive_chunk(trip_ids)
            processed += len(trip_ids)
            pct = int(processed / total * 100) if total else 0
            self.stdout.write(f"  Progress: {processed}/{total} ({pct}%)")
        self._persist_last_trip_info(all_vehicle_ids)
        return processed

    def handle(self, *args, **options):
        days = options["days"]
        chunk_size = options["chunk_size"]
        dry_run = options["dry_run"]
        skip_restore = options["skip_restore"]
        cutoff = timezone.now() - timedelta(days=days)

        qs = Trip.objects.filter(self._old_enough_filter(cutoff))

        if options["from_date"]:
            from datetime import datetime as dt

            from_date = dt.strptime(options["from_date"], "%Y-%m-%d")
            from_date = timezone.make_aware(
                from_date, timezone.get_current_timezone()
            )
            qs = qs.filter(
                Q(trip_end_at__gte=from_date)
                | Q(
                    trip_end_at__isnull=True,
                    trip_updated_at__gte=from_date,
                )
            )

        total_archived = 0
        if not qs.exists():
            self.stdout.write("No trips to archive.")
        else:
            self.stdout.write(
                f"Archiving {qs.count()} trip(s) older than {cutoff.date()}"
            )
            if not dry_run:
                total_archived = self._process_queryset(qs, chunk_size)

        # Keep the most recent trip live for every vehicle that has ever
        # had one, even when nothing was archived this run - that is what
        # repairs vehicles whose trips were all archived before this rule
        # existed. Runs after _persist_last_trip_info so the last-tracked
        # pointer is still written from the archive first.
        restored = 0
        if not skip_restore:
            restored = self._restore_newest_trips(dry_run)

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Done. {total_archived} trip(s) archived, "
                    f"{restored} most-recent trip(s) left live."
                )
            )
