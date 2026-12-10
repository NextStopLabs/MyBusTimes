from django.core.management.base import BaseCommand
from django.db import connection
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


BATCH_DEFAULT = 50000


class Command(BaseCommand):
    help = (
        "Delete archived trips (tracking_triparchive) based on the owning "
        "company's owner subscription plan. "
        "Expected flow: all trips are first archived after 14 days "
        "(archive_old_trips --days 14), then they sit in the archive for "
        "Free=6 months, Basic=1 year, Pro=5 years before this command deletes them. "
        "Per-plan batched deletes: each plan runs DELETEs capped at "
        "--batch-size rows via an indexed JOIN (fleet/operator/owner), so "
        "only rows that are actually old enough are ever touched."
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
            default=BATCH_DEFAULT,
            help="Rows deleted per statement (default: 50000). "
            "Smaller = shorter statements, more of them. "
            "Alias: --batch-size.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=None,
            help="Same as --chunk-size (rows deleted per statement).",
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
            help="Skip archived trips with no vehicle / deleted vehicle. "
            "By default unattributed rows are deleted using the Free retention window.",
        )

    # ------------------------------------------------------------------ helpers

    def _table(self, model):
        return connection.ops.quote_name(model._meta.db_table)

    def _date_pred(self, alias, cutoff_ph="%s"):
        """Rows whose trip date is older than the cutoff."""
        qn = connection.ops.quote_name
        end = f"{alias}.{qn('trip_end_at')}"
        upd = f"{alias}.{qn('trip_updated_at')}"
        return (
            f"({end} < {cutoff_ph} OR ({end} IS NULL AND {upd} < {cutoff_ph}))"
        )

    def _plan_pred(self, user_alias, plan):
        qn = connection.ops.quote_name
        col = f"{user_alias}.{qn('sub_plan')}"
        if plan == "pro":
            return f"{col} IN ('pro', 'premium')"
        if plan == "basic":
            return f"{col} = 'basic'"
        return f"({col} IS NULL OR {col} NOT IN ('pro', 'premium', 'basic'))"

    def _scope_sql(self, operator_code, username):
        """Extra JOIN filters + params for narrow scopes."""
        qn = connection.ops.quote_name
        sql = ""
        params = []
        if operator_code:
            sql += f" AND o.{qn('operator_code')} = %s"
            params.append(operator_code)
        if username:
            sql += f" AND u.{qn('username')} = %s"
            params.append(username)
        return sql, params

    def _count_for_plan(self, plan, cutoff, scope_sql, scope_params, only_ended):
        qn = connection.ops.quote_name
        t = self._table(TripArchive)
        fleet_tbl = self._table(fleet)
        op_tbl = self._table(MBTOperator)
        user_tbl = self._table(CustomUser)
        sql = (
            f"SELECT COUNT(*) FROM {t} a "
            f"JOIN {fleet_tbl} v ON v.{qn('id')} = a.{qn('trip_vehicle_id')} "
            f"JOIN {op_tbl} o ON o.{qn('id')} = v.{qn('operator_id')} "
            f"JOIN {user_tbl} u ON u.{qn('id')} = o.{qn('owner_id')} "
            f"WHERE {self._plan_pred('u', plan)}{scope_sql} "
            f"AND {self._date_pred('a')}"
        )
        params = list(scope_params) + [cutoff, cutoff]
        if only_ended:
            sql += f" AND a.{qn('trip_ended')}"
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def _delete_batch_for_plan(
        self, plan, cutoff, scope_sql, scope_params, only_ended, batch
    ):
        """Delete up to ``batch`` rows for one plan. Returns rows deleted."""
        qn = connection.ops.quote_name
        t = self._table(TripArchive)
        fleet_tbl = self._table(fleet)
        op_tbl = self._table(MBTOperator)
        user_tbl = self._table(CustomUser)
        aid = qn("archive_id")
        inner = (
            f"SELECT a.{aid} FROM {t} a "
            f"JOIN {fleet_tbl} v ON v.{qn('id')} = a.{qn('trip_vehicle_id')} "
            f"JOIN {op_tbl} o ON o.{qn('id')} = v.{qn('operator_id')} "
            f"JOIN {user_tbl} u ON u.{qn('id')} = o.{qn('owner_id')} "
            f"WHERE {self._plan_pred('u', plan)}{scope_sql} "
            f"AND {self._date_pred('a')}"
        )
        params = list(scope_params) + [cutoff, cutoff]
        if only_ended:
            inner += f" AND a.{qn('trip_ended')}"
        inner += " LIMIT %s"
        params.append(batch)
        sql = f"DELETE FROM {t} WHERE {aid} IN ({inner})"
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount

    def _count_unattributed(self, free_cutoff, only_ended):
        qn = connection.ops.quote_name
        t = self._table(TripArchive)
        fleet_tbl = self._table(fleet)
        vid = f"a.{qn('trip_vehicle_id')}"
        sql = (
            f"SELECT COUNT(*) FROM {t} a "
            f"WHERE ({vid} IS NULL OR NOT EXISTS "
            f"(SELECT 1 FROM {fleet_tbl} v WHERE v.{qn('id')} = {vid})) "
            f"AND {self._date_pred('a')}"
        )
        params = [free_cutoff, free_cutoff]
        if only_ended:
            sql += f" AND a.{qn('trip_ended')}"
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def _delete_unattributed_batch(self, free_cutoff, only_ended, batch):
        qn = connection.ops.quote_name
        t = self._table(TripArchive)
        fleet_tbl = self._table(fleet)
        aid = qn("archive_id")
        vid = f"a.{qn('trip_vehicle_id')}"
        inner = (
            f"SELECT a.{aid} FROM {t} a "
            f"WHERE ({vid} IS NULL OR NOT EXISTS "
            f"(SELECT 1 FROM {fleet_tbl} v WHERE v.{qn('id')} = {vid})) "
            f"AND {self._date_pred('a')}"
        )
        params = [free_cutoff, free_cutoff]
        if only_ended:
            inner += f" AND a.{qn('trip_ended')}"
        inner += " LIMIT %s"
        params.append(batch)
        sql = f"DELETE FROM {t} WHERE {aid} IN ({inner})"
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount

    # ------------------------------------------------------------------ handle

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        only_ended = options["only_ended"]
        batch = options["batch_size"] or options["chunk_size"]
        now = timezone.now()
        started = time.monotonic()
        verb = "would be deleted" if dry_run else "deleted"

        retention = {
            "free": relativedelta(months=options["free_months"]),
            "basic": relativedelta(years=options["basic_years"]),
            "pro": relativedelta(years=options["pro_years"]),
        }
        cutoffs = {plan: now - delta for plan, delta in retention.items()}

        operator_code = options["operator_code"]
        username = options["username"]
        narrow = bool(operator_code or username)

        if operator_code and not MBTOperator.objects.filter(
            operator_code=operator_code
        ).exists():
            self.stdout.write(
                self.style.ERROR(
                    f"Operator with code '{operator_code}' not found."
                )
            )
            return
        if username and not CustomUser.objects.filter(username=username).exists():
            self.stdout.write(
                self.style.ERROR(f"User '{username}' not found.")
            )
            return

        if options["plans"]:
            wanted = [
                normalize_plan(p)
                for p in options["plans"].split(",")
                if p.strip()
            ]
            # de-dupe, keep free/basic/pro order
            wanted = [p for p in ("free", "basic", "pro") if p in wanted]
            if not wanted:
                self.stdout.write("No valid plans in --plans.")
                return
        else:
            wanted = ["free", "basic", "pro"]

        do_unattributed = (
            not options["skip_orphans"] and "free" in wanted and not narrow
        )

        self.stdout.write(
            f"Mode: {'DRY-RUN (no changes)' if dry_run else 'LIVE DELETE'} | "
            f"batch={batch:,} only_ended={only_ended} "
            f"skip_orphans={options['skip_orphans']} started {now.isoformat()}"
        )
        self.stdout.write(
            "Archive retention cutoffs (archived trips older than this are deleted): "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()}" for plan in wanted
            )
        )
        if narrow:
            self.stdout.write(
                f"  narrow scope: operator_code={operator_code} username={username}"
            )
        if not do_unattributed:
            self.stdout.write("  unattributed rows (no/deleted vehicle) will be skipped.")

        scope_sql, scope_params = self._scope_sql(operator_code, username)

        total = 0
        for plan in wanted:
            cutoff = cutoffs[plan]
            if dry_run:
                c0 = time.monotonic()
                n = self._count_for_plan(
                    plan, cutoff, scope_sql, scope_params, only_ended
                )
                total += n
                self.stdout.write(
                    f"  plan {plan}: +{n:,} {verb} "
                    f"({time.monotonic() - c0:.1f}s)"
                )
                continue
            plan_total = 0
            while True:
                c0 = time.monotonic()
                n = self._delete_batch_for_plan(
                    plan, cutoff, scope_sql, scope_params, only_ended, batch
                )
                plan_total += n
                total += n
                if n:
                    self.stdout.write(
                        f"  plan {plan}: +{n:,} {verb} "
                        f"({time.monotonic() - c0:.1f}s, "
                        f"plan total {plan_total:,}, total {total:,})"
                    )
                if n < batch:
                    break
            if not plan_total:
                self.stdout.write(f"  plan {plan}: nothing to delete.")

        if do_unattributed:
            if dry_run:
                n = self._count_unattributed(cutoffs["free"], only_ended)
                total += n
                self.stdout.write(
                    f"  unattributed (Free window): +{n:,} {verb}"
                )
            else:
                self.stdout.write(
                    "Unattributed pass: rows with no/deleted vehicle (Free window) ..."
                )
                unatt_total = 0
                while True:
                    c0 = time.monotonic()
                    n = self._delete_unattributed_batch(
                        cutoffs["free"], only_ended, batch
                    )
                    unatt_total += n
                    total += n
                    if n:
                        self.stdout.write(
                            f"  unattributed: +{n:,} {verb} "
                            f"({time.monotonic() - c0:.1f}s, total {total:,})"
                        )
                    if n < batch:
                        break
                if not unatt_total:
                    self.stdout.write("  unattributed: nothing to delete.")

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
