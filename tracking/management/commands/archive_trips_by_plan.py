from django.core.management.base import BaseCommand
from django.db.models import Q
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


def chunk_list(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


class Command(BaseCommand):
    help = (
        "Delete archived trips (tracking_triparchive) based on the owning "
        "company's owner subscription plan. "
        "Expected flow: all trips are first archived after 14 days "
        "(archive_old_trips --days 14), then they sit in the archive for "
        "Free=6 months, Basic=1 year, Pro=5 years before this command deletes them. "
        "Works in small indexed batches (by vehicle, paged by primary key) so it "
        "does not hit the statement timeout on large archive tables."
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
            default=2000,
            help="Archive rows fetched/deleted per statement (default: 2000). "
            "Keep this small so no single statement hits the statement timeout.",
        )
        parser.add_argument(
            "--vehicle-batch",
            type=int,
            default=500,
            help="Vehicles per batch query (default: 500).",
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

    def _vehicle_ids_for_operators(self, op_ids):
        """All fleet IDs currently belonging to the given operators.

        One query per call; callers pass operator chunks so the IN list stays small.
        """
        return list(
            fleet.objects.filter(operator_id__in=op_ids).values_list("id", flat=True)
        )

    def _count_vehicle_batch(self, vehicle_ids, cutoff, only_ended):
        return (
            TripArchive.objects.filter(trip_vehicle_id__in=vehicle_ids)
            .filter(self._old_enough_filter(cutoff, only_ended))
            .count()
        )

    def _delete_vehicle_batch(self, vehicle_ids, cutoff, only_ended, page_size, label):
        """Delete one vehicle batch's expired archive rows, PK-paged.

        Every statement touches at most page_size rows via indexed lookups,
        so none of them can run into the statement timeout.
        """
        deleted = 0
        last_id = 0
        pages = 0
        while True:
            ids = list(
                TripArchive.objects.filter(
                    trip_vehicle_id__in=vehicle_ids, archive_id__gt=last_id
                )
                .filter(self._old_enough_filter(cutoff, only_ended))
                .order_by("archive_id")
                .values_list("archive_id", flat=True)[:page_size]
            )
            if not ids:
                break
            last_id = ids[-1]
            n, _ = TripArchive.objects.filter(archive_id__in=ids).delete()
            deleted += n
            pages += 1
            if self.verbosity > 1:
                self.stdout.write(f"  [{label}] deleted {deleted} so far ...")
        return deleted

    def _count_orphans(self, cutoff, only_ended):
        return (
            TripArchive.objects.filter(trip_vehicle__isnull=True)
            .filter(self._old_enough_filter(cutoff, only_ended))
            .count()
        )

    def _delete_orphans(self, cutoff, only_ended, page_size):
        deleted = 0
        last_id = 0
        while True:
            ids = list(
                TripArchive.objects.filter(
                    trip_vehicle__isnull=True, archive_id__gt=last_id
                )
                .filter(self._old_enough_filter(cutoff, only_ended))
                .order_by("archive_id")
                .values_list("archive_id", flat=True)[:page_size]
            )
            if not ids:
                break
            last_id = ids[-1]
            n, _ = TripArchive.objects.filter(archive_id__in=ids).delete()
            deleted += n
            if self.verbosity > 1:
                self.stdout.write(f"  [orphans] deleted {deleted} so far ...")
        return deleted

    def handle(self, *args, **options):
        self.verbosity = options.get("verbosity", 1)
        page_size = options["chunk_size"]
        vehicle_batch = options["vehicle_batch"]
        dry_run = options["dry_run"]
        only_ended = options["only_ended"]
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
            f"Mode: {'DRY-RUN (no changes)' if dry_run else 'LIVE DELETE'} | "
            f"vehicle_batch={vehicle_batch} page_size={page_size} "
            f"| only_ended={only_ended} skip_orphans={options['skip_orphans']} "
            f"| started {now.isoformat()}"
        )
        self.stdout.write(
            "Archive retention cutoffs (archived trips older than this are deleted): "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()} ({len(plan_operator_ids.get(plan, []))} operators)"
                for plan in plan_operator_ids
            )
        )
        if only_ended:
            self.stdout.write("Only deleting archived trips with trip_ended=True.")

        total = 0
        for plan, op_ids in plan_operator_ids.items():
            if not op_ids:
                self.stdout.write(f"[{plan}] No operators, skipping.")
                continue
            cutoff = cutoffs[plan]
            label = f"{plan} < {cutoff.date()}"
            self.stdout.write(
                f"[{label}] Processing {len(op_ids)} operators "
                f"in chunks of {vehicle_batch} ..."
            )
            plan_started = time.monotonic()
            plan_total = 0
            done_ops = 0
            # Keep every statement small: resolve vehicles per operator chunk,
            # then count/delete per vehicle batch via the trip_vehicle index.
            for op_chunk in chunk_list(op_ids, vehicle_batch):
                chunk_started = time.monotonic()
                done_ops += len(op_chunk)
                vehicle_ids = self._vehicle_ids_for_operators(list(op_chunk))
                if not vehicle_ids:
                    self.stdout.write(
                        f"  [{label}] operators {done_ops}/{len(op_ids)}: "
                        f"no vehicles, skipped "
                        f"({time.monotonic() - chunk_started:.1f}s)"
                    )
                    continue
                chunk_total = 0
                for v_batch in chunk_list(vehicle_ids, vehicle_batch):
                    if dry_run:
                        chunk_total += self._count_vehicle_batch(
                            v_batch, cutoff, only_ended
                        )
                    else:
                        chunk_total += self._delete_vehicle_batch(
                            v_batch, cutoff, only_ended, page_size, label
                        )
                plan_total += chunk_total
                self.stdout.write(
                    f"  [{label}] operators {done_ops}/{len(op_ids)}: "
                    f"{len(vehicle_ids)} vehicles -> "
                    f"{chunk_total} {verb} "
                    f"({time.monotonic() - chunk_started:.1f}s, "
                    f"plan total {plan_total}, "
                    f"{time.monotonic() - plan_started:.0f}s elapsed)"
                )
            total += plan_total
            self.stdout.write(
                f"  [{label}] done: {plan_total} archived trip(s) {verb} "
                f"({len(op_ids)} operators, {time.monotonic() - plan_started:.0f}s)"
            )

        if not options["skip_orphans"] and "free" in plan_operator_ids:
            self.stdout.write(
                "[orphans] Checking archived trips with no vehicle "
                f"(free window < {cutoffs['free'].date()}) ..."
            )
            orphan_started = time.monotonic()
            if dry_run:
                orphans = self._count_orphans(cutoffs["free"], only_ended)
                self.stdout.write(
                    f"  [orphans, free window] {orphans} archived trip(s) "
                    f"would be deleted ({time.monotonic() - orphan_started:.1f}s)"
                )
                total += orphans
            else:
                deleted_orphans = self._delete_orphans(
                    cutoffs["free"], only_ended, page_size
                )
                self.stdout.write(
                    f"  [orphans] done: {deleted_orphans} archived trip(s) deleted "
                    f"({time.monotonic() - orphan_started:.1f}s)"
                )
                total += deleted_orphans
        else:
            self.stdout.write("[orphans] Skipped.")

        self.stdout.write(
            f"Finished in {time.monotonic() - started:.0f}s. "
            f"Total: {total} archived trip(s) "
            f"{'would be deleted' if dry_run else 'deleted'}."
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Done. {total} archived trip(s) deleted.")
            )
