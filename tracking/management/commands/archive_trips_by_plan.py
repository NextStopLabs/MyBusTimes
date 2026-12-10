from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from dateutil.relativedelta import relativedelta

import datetime
import time

from fleet.models import MBTOperator, fleet
from main.models import CustomUser
from tracking.models import TripArchive


CANONICAL_PLAN = {
    "free": "free",
    "basic": "basic",
    "pro": "pro",
    "premium": "pro",
}


def normalize_plan(raw_plan):
    plan = (raw_plan or "free").strip().lower()
    return CANONICAL_PLAN.get(plan, "free")


def chunk_list(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _as_aware(dt):
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, datetime.timezone.utc)
    return dt


# Narrow scopes (single operator / single user) with at most this many vehicles
# are restricted in SQL via trip_vehicle_id__in. Larger scopes use the
# date-ordered scan with plan checks in Python.
NARROW_SCOPE_VEHICLE_LIMIT = 20000
# Vehicle IDs resolved per bulk fleet lookup.
VEHICLE_LOOKUP_BATCH = 10000
# Archive IDs per single DELETE statement.
DELETE_BATCH = 5000


class Command(BaseCommand):
    help = (
        "Delete archived trips (tracking_triparchive) based on the owning "
        "company's owner subscription plan. "
        "Expected flow: all trips are first archived after 14 days "
        "(archive_old_trips --days 14), then they sit in the archive for "
        "Free=6 months, Basic=1 year, Pro=5 years before this command deletes them. "
        "Date-driven: seeks straight to old rows via the trip_end_at index and "
        "resolves each row's plan from a cached vehicle map, so it never issues "
        "giant joins/counts that hit the statement timeout."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be deleted without making changes.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=10000,
            help="Archive rows scanned per query (default: 10000).",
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
            help="Archive retention for Free owners in months (default: 6).",
        )
        parser.add_argument(
            "--basic-years",
            type=int,
            default=1,
            help="Archive retention for Basic owners in years (default: 1).",
        )
        parser.add_argument(
            "--pro-years",
            type=int,
            default=5,
            help="Archive retention for Pro/Premium owners in years (default: 5).",
        )
        parser.add_argument(
            "--only-ended",
            action="store_true",
            help="Only delete archived trips with trip_ended=True.",
        )
        parser.add_argument(
            "--skip-orphans",
            action="store_true",
            help="Skip archived trips with no vehicle (cannot attribute an owner plan). "
            "By default orphans are deleted using the Free retention window.",
        )

    def _old_enough_filter(self, cutoff, only_ended=False):
        base = Q(trip_end_at__lt=cutoff) | Q(
            trip_end_at__isnull=True, trip_updated_at__lt=cutoff
        )
        if only_ended:
            return base & Q(trip_ended=True)
        return base

    def _check_date_index(self):
        """Confirm the trip_end_at index exists before the date-driven scan.

        Without it the ORDER BY trip_end_at pages would sort the whole archive
        table and hit the statement timeout. Fail fast with a clear message.
        """
        table = TripArchive._meta.db_table
        if connection.vendor != "postgresql":
            self.stdout.write(
                f"  (non-PostgreSQL backend, skipping index check on {table})"
            )
            return
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = ANY (current_schemas(false)) AND tablename = %s "
                "ORDER BY indexname",
                [table],
            )
            names = [row[0] for row in cursor.fetchall()]
        self.stdout.write(f"  indexes on {table}: {', '.join(names) or '(none found)'}")
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT 1 FROM pg_index i
                   JOIN pg_class t ON t.oid = i.indrelid
                   JOIN pg_namespace n ON n.oid = t.relnamespace
                     AND n.nspname = ANY (current_schemas(false))
                   JOIN pg_attribute a ON a.attrelid = t.oid
                     AND a.attnum = ANY (i.indkey)
                   WHERE t.relname = %s AND a.attname = 'trip_end_at' LIMIT 1""",
                [table],
            )
            has_index = cursor.fetchone() is not None
        if not has_index:
            raise CommandError(
                f"No index on {table}.trip_end_at found. The date-driven scan needs "
                f"it (expected index tracking_tr_trip_en_bd3d1e_idx). Refusing to run "
                f"rather than timing out on a full-table sort."
            )
        self.stdout.write("  trip_end_at index present, using date-driven scan.")

    def _resolve_vehicles(self, vehicle_ids):
        """Fill the vehicle -> cutoff cache. Unknown/stale IDs get orphan policy."""
        missing = [v for v in set(vehicle_ids) if v not in self._veh_cache]
        for batch in chunk_list(missing, VEHICLE_LOOKUP_BATCH):
            for vid, op_id in fleet.objects.filter(id__in=batch).values_list(
                "id", "operator_id"
            ):
                # None = out of scope (or filtered out) -> row is skipped.
                self._veh_cache[vid] = self._op_cutoff.get(op_id)
        for vid in missing:
            # Vehicle row gone (or never existed): fall back to orphan policy,
            # which itself may be None (= skip).
            self._veh_cache.setdefault(vid, self._orphan_cutoff)

    def _cutoff_for(self, vehicle_id):
        if vehicle_id is None:
            return self._orphan_cutoff
        return self._veh_cache.get(vehicle_id)

    def _flush_delete(self, archive_ids):
        if not archive_ids:
            return 0
        deleted = 0
        for batch in chunk_list(list(archive_ids), DELETE_BATCH):
            n, _ = TripArchive.objects.filter(archive_id__in=batch).delete()
            deleted += n
        return deleted

    def _log_progress(self, stage, scanned, matched, started):
        elapsed = time.monotonic() - started
        rate = scanned / elapsed if elapsed > 0 else 0
        verb = "would delete" if self.dry_run else "deleted"
        self.stdout.write(
            f"  [{stage}] scanned {scanned} rows ({rate:.0f}/s, {elapsed:.0f}s) -> "
            f"{matched} {verb} so far"
        )

    def _process_page(self, rows, date_attr):
        """Count/delete one page of candidate rows. Returns (scanned, matched)."""
        self._resolve_vehicles([r[1] for r in rows if r[1] is not None])
        matched_ids = []
        for archive_id, vehicle_id, end_at, updated_at, ended in rows:
            if self.only_ended and not ended:
                continue
            cutoff = self._cutoff_for(vehicle_id)
            if cutoff is None:
                continue
            row_date = _as_aware(end_at if date_attr == "end" else updated_at)
            if row_date is None:
                continue
            if row_date < cutoff:
                matched_ids.append(archive_id)
        if self.dry_run:
            return len(rows), len(matched_ids)
        return len(rows), self._flush_delete(matched_ids)

    def handle(self, *args, **options):
        self.verbosity = options.get("verbosity", 1)
        self.dry_run = options["dry_run"]
        self.only_ended = options["only_ended"]
        page_size = options["chunk_size"]
        now = timezone.now()
        started = time.monotonic()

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

        # operator_id -> its plan cutoff; vehicle cache filled lazily per page.
        self._op_cutoff = {}
        for plan, op_ids in plan_operator_ids.items():
            for op_id in op_ids:
                self._op_cutoff[op_id] = cutoffs[plan]
        self._veh_cache = {}

        narrow = bool(options["operator_code"] or options["username"])
        do_orphans = (
            not options["skip_orphans"]
            and "free" in plan_operator_ids
            and not narrow
        )
        # Orphan rows (no vehicle) fall back to the Free window when enabled,
        # otherwise they are skipped (cached as None).
        self._orphan_cutoff = cutoffs["free"] if do_orphans else None

        # Newest cutoff bounds the scan: only rows older than this can qualify.
        scan_bound = max(cutoffs[plan] for plan in plan_operator_ids)

        self.stdout.write(
            f"Mode: {'DRY-RUN (no changes)' if self.dry_run else 'LIVE DELETE'} | "
            f"page_size={page_size} only_ended={self.only_ended} "
            f"skip_orphans={options['skip_orphans']} started {now.isoformat()}"
        )
        self.stdout.write(
            "Archive retention cutoffs (archived trips older than this are deleted): "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()} ({len(plan_operator_ids.get(plan, []))} operators)"
                for plan in plan_operator_ids
            )
        )
        self.stdout.write(
            "Note: totals are running counts, not precomputed totals "
            "(a full COUNT is what timed out before)."
        )
        self._check_date_index()

        # Narrow scopes (one operator / one user) can be restricted in SQL.
        restriction = None
        if narrow:
            all_op_ids = [op for ops in plan_operator_ids.values() for op in ops]
            vids = list(
                fleet.objects.filter(operator_id__in=all_op_ids).values_list(
                    "id", flat=True
                )
            )
            self.stdout.write(
                f"  narrow scope: {len(all_op_ids)} operators -> {len(vids)} vehicles"
            )
            if not vids:
                self.stdout.write("  no vehicles in scope, nothing to do.")
            elif len(vids) <= NARROW_SCOPE_VEHICLE_LIMIT:
                restriction = vids
                self.stdout.write(
                    f"  restricting scan to these {len(vids)} vehicles in SQL"
                )
            else:
                self.stdout.write(
                    f"  too many vehicles for SQL restriction "
                    f"(>{NARROW_SCOPE_VEHICLE_LIMIT}), full date scan with "
                    f"plan checks in Python"
                )
        if not do_orphans:
            self.stdout.write("  orphan rows (no vehicle) will be skipped.")

        total_scanned = 0
        total_matched = 0

        # ---- Pass 1: rows with a trip_end_at older than the newest cutoff.
        # Pure index range scan: only deletion candidates are ever visited.
        self.stdout.write(
            f"Pass 1: trip_end_at < {scan_bound.date()} (date-index ordered) ..."
        )
        pass_started = time.monotonic()
        last_end = None
        last_id = 0
        while True:
            qs = TripArchive.objects.filter(trip_end_at__lt=scan_bound)
            if restriction is not None:
                qs = qs.filter(trip_vehicle_id__in=restriction)
            if last_end is not None:
                qs = qs.filter(
                    Q(trip_end_at__gt=last_end)
                    | Q(trip_end_at=last_end, archive_id__gt=last_id)
                )
            rows = list(
                qs.order_by("trip_end_at", "archive_id")
                .values_list(
                    "archive_id",
                    "trip_vehicle_id",
                    "trip_end_at",
                    "trip_updated_at",
                    "trip_ended",
                )[:page_size]
            )
            if not rows:
                break
            last_end = _as_aware(rows[-1][2])
            last_id = rows[-1][0]
            scanned, matched = self._process_page(rows, "end")
            total_scanned += scanned
            total_matched += matched
            self._log_progress("pass1", total_scanned, total_matched, pass_started)
        self.stdout.write(
            f"  [pass1] done: {total_matched} "
            f"{'would be deleted' if self.dry_run else 'deleted'} "
            f"({time.monotonic() - pass_started:.0f}s)"
        )

        # ---- Pass 2: rows with no trip_end_at (uses trip_updated_at instead).
        # NULL end dates live in the same btree, so this stays index-assisted.
        self.stdout.write(
            f"Pass 2: trip_end_at IS NULL and trip_updated_at < {scan_bound.date()} ..."
        )
        pass_started = time.monotonic()
        pass_scanned = 0
        pass_matched = 0
        last_null_id = 0
        while True:
            qs = TripArchive.objects.filter(
                trip_end_at__isnull=True, trip_updated_at__lt=scan_bound
            )
            if restriction is not None:
                qs = qs.filter(trip_vehicle_id__in=restriction)
            if last_null_id:
                qs = qs.filter(archive_id__gt=last_null_id)
            rows = list(
                qs.order_by("archive_id")
                .values_list(
                    "archive_id",
                    "trip_vehicle_id",
                    "trip_end_at",
                    "trip_updated_at",
                    "trip_ended",
                )[:page_size]
            )
            if not rows:
                break
            last_null_id = rows[-1][0]
            scanned, matched = self._process_page(rows, "updated")
            pass_scanned += scanned
            pass_matched += matched
            total_scanned += scanned
            total_matched += matched
            self._log_progress(
                "pass2", pass_scanned, pass_matched, pass_started
            )
        self.stdout.write(
            f"  [pass2] done: {pass_matched} "
            f"{'would be deleted' if self.dry_run else 'deleted'} "
            f"({time.monotonic() - pass_started:.0f}s)"
        )

        self.stdout.write(
            f"Finished in {time.monotonic() - started:.0f}s. "
            f"Scanned {total_scanned} candidate rows, total {total_matched} "
            f"{'would be deleted' if self.dry_run else 'deleted'}."
        )
        if self.dry_run:
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Done. {total_matched} archived trip(s) deleted."
                )
            )
