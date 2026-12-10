from django.core.management.base import BaseCommand
from django.db import connection
from django.db.models import Max, Min
from django.utils import timezone
from dateutil.relativedelta import relativedelta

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


CHUNK_RANGE_DEFAULT = 500000
NARROW_SCOPE_VEHICLE_LIMIT = 20000


class Command(BaseCommand):
    help = (
        "Delete archived trips (tracking_triparchive) based on the owning "
        "company's owner subscription plan. "
        "Expected flow: all trips are first archived after 14 days "
        "(archive_old_trips --days 14), then they sit in the archive for "
        "Free=6 months, Basic=1 year, Pro=5 years before this command deletes them. "
        "Server-side chunked deletes: each archive_id range is purged with a "
        "single DELETE whose EXISTS subquery joins fleet/operator/owner inline, "
        "so even 100M+ row archives complete without statement timeouts. "
        "No TEMP tables are used, so this is safe behind transaction-pooling "
        "proxies (e.g. PgBouncer) where TEMP tables can vanish between statements."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count what would be deleted without making changes.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=CHUNK_RANGE_DEFAULT,
            help="archive_id range per chunked statement (default: 500000). "
            "Smaller = shorter statements, more of them.",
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

    # ------------------------------------------------------------------ helpers

    def _table(self, model):
        return connection.ops.quote_name(model._meta.db_table)

    def _older_than(self, end_col, upd_col):
        """SQL fragment: the trip date is older than the cutoff (%s, %s)."""
        return f"({end_col} < %s OR ({end_col} IS NULL AND {upd_col} < %s))"

    def _match_sql_and_params(
        self, only_ended, cutoffs, wanted, op_ids=None, include_stale=False
    ):
        """Build the per-row match condition and its params.

        Each archived row matches when its vehicle's operator owner plan
        cutoff is older than the trip date. Only branches for ``wanted``
        plans are included, so ``--plans`` filtering needs no giant ID list.
        ``op_ids`` is only used for huge narrow scopes that cannot use a
        per-chunk vehicle list. ``include_stale`` folds in rows whose vehicle
        was deleted (attributed to the Free window, as before).
        """
        qn = connection.ops.quote_name
        fleet_tbl = self._table(fleet)
        op_tbl = self._table(MBTOperator)
        user_tbl = self._table(CustomUser)
        qid = qn("id")
        vid = qn("trip_vehicle_id")
        end = qn("trip_end_at")
        upd = qn("trip_updated_at")
        sub_plan = qn("sub_plan")
        pred = self._older_than(end, upd)

        branches = []
        branch_params = []
        if "pro" in wanted:
            branches.append(f"(u.{sub_plan} IN ('pro', 'premium') AND {pred})")
            branch_params.extend([cutoffs["pro"], cutoffs["pro"]])
        if "basic" in wanted:
            branches.append(f"(u.{sub_plan} = 'basic' AND {pred})")
            branch_params.extend([cutoffs["basic"], cutoffs["basic"]])
        if "free" in wanted:
            branches.append(
                f"((u.{sub_plan} IS NULL "
                f"OR u.{sub_plan} NOT IN ('pro', 'premium', 'basic')) "
                f"AND {pred})"
            )
            branch_params.extend([cutoffs["free"], cutoffs["free"]])

        conds = [f"v.{qid} = {vid}"]
        pre_params = []
        if op_ids is not None:
            op_ids = list(op_ids)
            if connection.vendor == "postgresql":
                conds.append(f"o.{qid} = ANY(%s)")
                pre_params.append(op_ids)
            else:
                placeholders = ", ".join(["%s"] * len(op_ids))
                conds.append(f"o.{qid} IN ({placeholders})")
                pre_params.extend(op_ids)
        conds.append(f"({' OR '.join(branches)})")
        exists = (
            f"EXISTS (SELECT 1 FROM {fleet_tbl} v "
            f"JOIN {op_tbl} o ON o.{qid} = v.{qn('operator_id')} "
            f"JOIN {user_tbl} u ON u.{qid} = o.{qn('owner_id')} "
            f"WHERE {' AND '.join(conds)})"
        )
        params = pre_params + branch_params

        if include_stale:
            stale = (
                f"({vid} IS NOT NULL AND NOT EXISTS "
                f"(SELECT 1 FROM {fleet_tbl} vv WHERE vv.{qid} = {vid}) "
                f"AND {self._older_than(end, upd)})"
            )
            match = f"({exists} OR {stale})"
            params = params + [cutoffs["free"], cutoffs["free"]]
        else:
            match = exists
        if only_ended:
            match += f" AND {qn('trip_ended')}"
        return match, params

    def _count_chunk(self, lo, hi, restriction, match_sql, match_params):
        t = self._table(TripArchive)
        aid = connection.ops.quote_name("archive_id")
        vid = connection.ops.quote_name("trip_vehicle_id")
        sql = f"SELECT COUNT(*) FROM {t} WHERE {aid} BETWEEN %s AND %s "
        params = [lo, hi]
        if restriction is not None and connection.vendor == "postgresql":
            sql += f"AND {vid} = ANY(%s) "
            params.append(list(restriction))
        sql += f"AND {match_sql}"
        params.extend(match_params)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def _delete_chunk(self, lo, hi, restriction, match_sql, match_params):
        t = self._table(TripArchive)
        aid = connection.ops.quote_name("archive_id")
        vid = connection.ops.quote_name("trip_vehicle_id")
        sql = f"DELETE FROM {t} WHERE {aid} BETWEEN %s AND %s "
        params = [lo, hi]
        if restriction is not None and connection.vendor == "postgresql":
            sql += f"AND {vid} = ANY(%s) "
            params.append(list(restriction))
        sql += f"AND {match_sql}"
        params.extend(match_params)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount

    def _orphan_chunk(self, lo, hi, free_cutoff, only_ended, dry_run):
        t = self._table(TripArchive)
        aid = connection.ops.quote_name("archive_id")
        vid = connection.ops.quote_name("trip_vehicle_id")
        end = connection.ops.quote_name("trip_end_at")
        upd = connection.ops.quote_name("trip_updated_at")
        cond = (
            f"{aid} BETWEEN %s AND %s AND {vid} IS NULL "
            f"AND ({end} < %s OR ({end} IS NULL AND {upd} < %s))"
        )
        if only_ended:
            cond += f" AND {connection.ops.quote_name('trip_ended')}"
        params = [lo, hi, free_cutoff, free_cutoff]
        with connection.cursor() as cursor:
            if dry_run:
                cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE {cond}", params)
                return cursor.fetchone()[0]
            cursor.execute(f"DELETE FROM {t} WHERE {cond}", params)
            return cursor.rowcount

    # ------------------------------------------------------------------ handle

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        only_ended = options["only_ended"]
        chunk_range = options["chunk_size"]
        now = timezone.now()
        started = time.monotonic()
        verb = "would be deleted" if dry_run else "deleted"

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

        plan_operator_ids = {"free": [], "basic": [], "pro": []}
        for op_id, sub_plan in operators.values_list("id", "owner__sub_plan"):
            plan_operator_ids[normalize_plan(sub_plan)].append(op_id)

        if options["plans"]:
            wanted_filter = {
                normalize_plan(p) for p in options["plans"].split(",") if p.strip()
            }
            for plan in list(plan_operator_ids):
                if plan not in wanted_filter:
                    plan_operator_ids.pop(plan, None)

        if not any(plan_operator_ids.values()):
            self.stdout.write("No operators matched the given filters.")
            return

        all_op_ids = [op for ops in plan_operator_ids.values() for op in ops]
        wanted = {plan for plan, ids in plan_operator_ids.items() if ids}
        narrow = bool(options["operator_code"] or options["username"])
        do_orphans = (
            not options["skip_orphans"] and "free" in plan_operator_ids and not narrow
        )

        self.stdout.write(
            f"Mode: {'DRY-RUN (no changes)' if dry_run else 'LIVE DELETE'} | "
            f"chunk_range={chunk_range:,} only_ended={only_ended} "
            f"skip_orphans={options['skip_orphans']} started {now.isoformat()}"
        )
        self.stdout.write(
            "Archive retention cutoffs (archived trips older than this are deleted): "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()} ({len(plan_operator_ids.get(plan, []))} operators)"
                for plan in plan_operator_ids
            )
        )

        # Narrow scopes (one operator / one user) get a vehicle restriction so
        # each chunk only touches their rows via the trip_vehicle index.
        restriction = None
        op_restriction = None
        if narrow:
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
                return
            if len(vids) <= NARROW_SCOPE_VEHICLE_LIMIT:
                restriction = vids
                self.stdout.write(
                    f"  restricting chunks to these {len(vids)} vehicles"
                )
            else:
                # Too many vehicles for a per-chunk vehicle list: scope the
                # plan join by operator instead.
                op_restriction = all_op_ids
                self.stdout.write(
                    "  too many vehicles for SQL restriction, scoping by operator"
                )
        if not do_orphans:
            self.stdout.write("  orphan rows (no vehicle) will be skipped.")

        # No TEMP tables (session-scoped: they vanish between statements behind
        # transaction-pooling proxies such as PgBouncer, which caused
        # `relation "tmp_archive_vehicle_cutoff" does not exist`). The plan
        # cutoff is evaluated inline via fleet/operator/owner joins instead.
        # Stale rows (vehicle deleted since) fall under the Free window, but
        # only when Free is in scope -- consistent with the orphan pass below.
        include_stale = not narrow and "free" in wanted
        match_sql, match_params = self._match_sql_and_params(
            only_ended,
            cutoffs,
            wanted,
            op_ids=op_restriction,
            include_stale=include_stale,
        )

        t0 = time.monotonic()
        n_vehicles = fleet.objects.filter(operator_id__in=all_op_ids).count()
        self.stdout.write(
            f"  scope: {len(all_op_ids):,} operators -> {n_vehicles:,} vehicles "
            f"({time.monotonic() - t0:.1f}s)"
        )

        bounds = TripArchive.objects.aggregate(mn=Min("archive_id"), mx=Max("archive_id"))
        if bounds["mn"] is None:
            self.stdout.write("Archive table is empty, nothing to do.")
            return
        mn, mx = bounds["mn"], bounds["mx"]
        n_chunks = (mx - mn) // chunk_range + 1
        self.stdout.write(
            f"  archive_id range {mn:,}..{mx:,} in {n_chunks} chunk(s) of up to "
            f"{chunk_range:,} ids"
        )

        total = 0
        chunk_no = 0
        for lo in range(mn, mx + 1, chunk_range):
            chunk_no += 1
            hi = min(lo + chunk_range - 1, mx)
            c0 = time.monotonic()
            if dry_run:
                n = self._count_chunk(lo, hi, restriction, match_sql, match_params)
            else:
                n = self._delete_chunk(lo, hi, restriction, match_sql, match_params)
            total += n
            dt = time.monotonic() - c0
            elapsed = time.monotonic() - started
            rate = total / elapsed if elapsed > 0 else 0
            remaining = n_chunks - chunk_no
            eta = remaining * (elapsed / chunk_no) if chunk_no else 0
            self.stdout.write(
                f"  chunk {chunk_no}/{n_chunks} ids {lo:,}-{hi:,}: "
                f"+{n:,} {verb} ({dt:.1f}s, total {total:,}, "
                f"{rate:,.0f}/s, ETA {eta / 60:.0f}m)"
            )

        if do_orphans:
            self.stdout.write("Orphan pass: rows with no vehicle (Free window) ...")
            orphan_total = 0
            chunk_no = 0
            for lo in range(mn, mx + 1, chunk_range):
                chunk_no += 1
                hi = min(lo + chunk_range - 1, mx)
                n = self._orphan_chunk(
                    lo, hi, cutoffs["free"], only_ended, dry_run
                )
                orphan_total += n
                if n:
                    self.stdout.write(
                        f"  orphan chunk {chunk_no}/{n_chunks}: +{n:,} {verb} "
                        f"(total orphans {orphan_total:,})"
                    )
            total += orphan_total

        self.stdout.write(
            f"Finished in {time.monotonic() - started:.0f}s. "
            f"Total: {total:,} archived trip(s) {verb}."
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Done. {total:,} archived trip(s) deleted.")
            )
