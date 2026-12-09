from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from dateutil.relativedelta import relativedelta

from fleet.models import MBTOperator
from main.models import CustomUser
from tracking.models import Trip


# Retention per owner plan:
#   Free  -> 6 months
#   Basic -> 1 year
#   Pro   -> 5 years
# "premium" is treated the same as "pro" (see fleet mapTile pro logic).
PLAN_RETENTION = {
    "free": relativedelta(months=6),
    "basic": relativedelta(years=1),
    "pro": relativedelta(years=5),
    "premium": relativedelta(years=5),
}

CANONICAL_PLAN = {
    "free": "free",
    "basic": "basic",
    "pro": "pro",
    "premium": "pro",
}


def normalize_plan(raw_plan):
    plan = (raw_plan or "free").strip().lower()
    return CANONICAL_PLAN.get(plan, "free")


class Command(BaseCommand):
    help = (
        "Archive trips based on the owning company's owner subscription plan. "
        "Free owners keep 6 months, Basic owners keep 1 year, Pro owners keep 5 years. "
        "Older trips are moved from tracking_trip to tracking_triparchive."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be archived without making changes.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=10000,
            help="Rows per bulk operation (default: 10000).",
        )
        parser.add_argument(
            "--operator-code",
            type=str,
            default=None,
            help="Only process the operator with this operator_code.",
        )
        parser.add_argument(
            "--username",
            type=str,
            default=None,
            help="Only process operators owned by this username.",
        )
        parser.add_argument(
            "--plans",
            type=str,
            default=None,
            help="Comma-separated plans to process (e.g. 'free,basic'). Default: all.",
        )
        parser.add_argument(
            "--free-months",
            type=int,
            default=6,
            help="Retention for Free owners in months (default: 6).",
        )
        parser.add_argument(
            "--basic-years",
            type=int,
            default=1,
            help="Retention for Basic owners in years (default: 1).",
        )
        parser.add_argument(
            "--pro-years",
            type=int,
            default=5,
            help="Retention for Pro/Premium owners in years (default: 5).",
        )
        parser.add_argument(
            "--only-ended",
            action="store_true",
            help="Only archive trips with trip_ended=True.",
        )

    def _old_enough_filter(self, cutoff, only_ended=False):
        base = Q(trip_end_at__lt=cutoff) | Q(
            trip_end_at__isnull=True, trip_updated_at__lt=cutoff
        )
        if only_ended:
            return base & Q(trip_ended=True)
        return base

    def _archive_chunk(self, trip_ids):
        self.stdout.write(
            f"  Archiving {len(trip_ids)} trip(s) "
            f"(IDs {min(trip_ids)}-{max(trip_ids)}) ...",
            ending=" ",
        )
        self.stdout.flush()

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE tracking_tracking SET tracking_trip_id = NULL "
                    "WHERE tracking_trip_id = ANY(%s)",
                    [list(trip_ids)],
                )
                # ActiveTrip is a computed cache with a hard FK to Trip.
                # Raw SQL bypasses Django's CASCADE, so stale ActiveTrip rows
                # must be deleted explicitly before the Trip rows are removed.
                cursor.execute(
                    "DELETE FROM tracking_activetrip WHERE trip_id = ANY(%s)",
                    [list(trip_ids)],
                )
                # Belt-and-braces: clear fleet.current_trip references explicitly
                # instead of relying on the DB-level ON DELETE SET NULL.
                cursor.execute(
                    "UPDATE fleet_fleet SET current_trip_id = NULL "
                    "WHERE current_trip_id = ANY(%s)",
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
                    """,
                    [list(trip_ids)],
                )
                cursor.execute(
                    "DELETE FROM tracking_trip WHERE trip_id = ANY(%s)",
                    [list(trip_ids)],
                )

        self.stdout.write(self.style.SUCCESS("done"))

    def _collect_vehicle_ids(self, trip_ids):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT trip_vehicle_id FROM tracking_trip "
                "WHERE trip_id = ANY(%s)",
                [list(trip_ids)],
            )
            return [row[0] for row in cursor.fetchall()]

    def _persist_last_trip_info(self, vehicle_ids, batch_size=5000):
        if not vehicle_ids:
            return 0
        self.stdout.write("  Persisting last trip info on vehicles ...")
        vehicle_ids = list(vehicle_ids)

        # Only touch vehicles that no longer have ANY live (unarchived) trips.
        vehicles_still_with_trips = set()
        for i in range(0, len(vehicle_ids), batch_size):
            chunk = vehicle_ids[i:i + batch_size]
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT DISTINCT trip_vehicle_id FROM tracking_trip "
                    "WHERE trip_vehicle_id = ANY(%s)",
                    [chunk],
                )
                vehicles_still_with_trips.update(row[0] for row in cursor.fetchall())

        eligible = [vid for vid in vehicle_ids if vid not in vehicles_still_with_trips]
        if not eligible:
            self.stdout.write("  updated 0 vehicle(s) (all still have live trips)")
            return 0

        total_updated = 0
        for i in range(0, len(eligible), batch_size):
            chunk = eligible[i:i + batch_size]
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
                for vehicle_id, trip_start_at, trip_route_num in cursor.fetchall():
                    if hasattr(trip_start_at, "isoformat"):
                        dt_str = trip_start_at.isoformat()
                    else:
                        dt_str = str(trip_start_at) if trip_start_at else None
                    updates.append((dt_str, trip_route_num or "", vehicle_id))
            if updates:
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "UPDATE fleet_fleet SET last_trip_datetime = %s, "
                        "last_trip_route_num = %s WHERE id = %s",
                        updates,
                    )
            total_updated += len(updates)
        self.stdout.write(f"  updated {total_updated} vehicle(s)")
        return total_updated

    def _process_queryset(self, qs, chunk_size, label):
        total = qs.count()
        if total == 0:
            self.stdout.write(f"  [{label}] No trips to archive.")
            return 0, set()
        self.stdout.write(f"  [{label}] Archiving {total} trip(s) ...")
        processed = 0
        last_id = 0
        vehicle_ids = set()
        while True:
            trip_ids = list(
                qs.filter(trip_id__gt=last_id)
                .order_by("trip_id")
                .values_list("trip_id", flat=True)[:chunk_size]
            )
            if not trip_ids:
                break
            last_id = trip_ids[-1]
            vehicle_ids.update(self._collect_vehicle_ids(trip_ids))
            self._archive_chunk(trip_ids)
            processed += len(trip_ids)
            pct = int(processed / total * 100) if total else 0
            self.stdout.write(f"  [{label}] Progress: {processed}/{total} ({pct}%)")
        return processed, vehicle_ids

    def handle(self, *args, **options):
        chunk_size = options["chunk_size"]
        dry_run = options["dry_run"]
        only_ended = options["only_ended"]
        now = timezone.now()

        retention = {
            "free": relativedelta(months=options["free_months"]),
            "basic": relativedelta(years=options["basic_years"]),
            "pro": relativedelta(years=options["pro_years"]),
        }
        cutoffs = {plan: now - delta for plan, delta in retention.items()}

        operators = MBTOperator.objects.select_related("owner").all()
        if options["operator_code"]:
            operators = operators.filter(operator_code=options["operator_code"])
            if not operators.exists():
                self.stdout.write(
                    self.style.ERROR(
                        f"Operator with code '{options['operator_code']}' not found."
                    )
                )
                return
        if options["username"]:
            try:
                user = CustomUser.objects.get(username=options["username"])
            except CustomUser.DoesNotExist:
                self.stdout.write(
                    self.style.ERROR(f"User '{options['username']}' not found.")
                )
                return
            operators = operators.filter(owner=user)

        # Group operator IDs by canonical owner plan.
        plan_operator_ids = {"free": [], "basic": [], "pro": []}
        for op_id, sub_plan in operators.values_list("id", "owner__sub_plan"):
            plan_operator_ids[normalize_plan(sub_plan)].append(op_id)

        if options["plans"]:
            wanted = {
                normalize_plan(p) for p in options["plans"].split(",") if p.strip()
            }
            for plan in list(plan_operator_ids):
                if plan not in wanted:
                    plan_operator_ids.pop(plan, None)

        if not any(plan_operator_ids.values()):
            self.stdout.write("No operators matched the given filters.")
            return

        self.stdout.write(
            "Retention cutoffs: "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()} ({len(plan_operator_ids.get(plan, []))} operators)"
                for plan in plan_operator_ids
            )
        )
        if only_ended:
            self.stdout.write("Only archiving trips with trip_ended=True.")
        if dry_run:
            for plan, op_ids in plan_operator_ids.items():
                if not op_ids:
                    continue
                count = Trip.objects.filter(
                    trip_vehicle__operator_id__in=op_ids
                ).filter(self._old_enough_filter(cutoffs[plan], only_ended)).count()
                self.stdout.write(
                    f"  [{plan}] {count} trip(s) would be archived "
                    f"(older than {cutoffs[plan].date()}, {len(op_ids)} operators)"
                )
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
            return

        total_archived = 0
        all_vehicle_ids = set()
        for plan, op_ids in plan_operator_ids.items():
            if not op_ids:
                continue
            qs = Trip.objects.filter(
                trip_vehicle__operator_id__in=op_ids
            ).filter(self._old_enough_filter(cutoffs[plan], only_ended))
            archived, vehicle_ids = self._process_queryset(
                qs, chunk_size, f"{plan} < {cutoffs[plan].date()}"
            )
            total_archived += archived
            all_vehicle_ids.update(vehicle_ids)

        self._persist_last_trip_info(all_vehicle_ids)
        self.stdout.write(
            self.style.SUCCESS(f"Done. {total_archived} trip(s) archived.")
        )
