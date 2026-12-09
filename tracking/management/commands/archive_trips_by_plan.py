from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone
from dateutil.relativedelta import relativedelta

from fleet.models import MBTOperator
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


class Command(BaseCommand):
    help = (
        "Delete archived trips (tracking_triparchive) based on the owning "
        "company's owner subscription plan. "
        "Expected flow: all trips are first archived after 14 days "
        "(archive_old_trips --days 14), then they sit in the archive for "
        "Free=6 months, Basic=1 year, Pro=5 years before this command deletes them."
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
            help="Rows per bulk delete (default: 10000).",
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

    def _delete_queryset(self, qs, chunk_size, label):
        total = qs.count()
        if total == 0:
            self.stdout.write(f"  [{label}] Nothing to delete.")
            return 0
        self.stdout.write(f"  [{label}] Deleting {total} archived trip(s) ...")
        deleted = 0
        last_id = 0
        while True:
            ids = list(
                qs.filter(archive_id__gt=last_id)
                .order_by("archive_id")
                .values_list("archive_id", flat=True)[:chunk_size]
            )
            if not ids:
                break
            last_id = ids[-1]
            count, _ = TripArchive.objects.filter(archive_id__in=ids).delete()
            deleted += count
            pct = int(deleted / total * 100) if total else 0
            self.stdout.write(f"  [{label}] Progress: {deleted}/{total} ({pct}%)")
        return deleted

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
            "Archive retention cutoffs (archived trips older than this are deleted): "
            + ", ".join(
                f"{plan} < {cutoffs[plan].date()} ({len(plan_operator_ids.get(plan, []))} operators)"
                for plan in plan_operator_ids
            )
        )
        if only_ended:
            self.stdout.write("Only deleting archived trips with trip_ended=True.")

        if dry_run:
            for plan, op_ids in plan_operator_ids.items():
                if not op_ids:
                    continue
                count = TripArchive.objects.filter(
                    trip_vehicle__operator_id__in=op_ids
                ).filter(self._old_enough_filter(cutoffs[plan], only_ended)).count()
                self.stdout.write(
                    f"  [{plan}] {count} archived trip(s) would be deleted "
                    f"(older than {cutoffs[plan].date()}, {len(op_ids)} operators)"
                )
            if not options["skip_orphans"] and "free" in plan_operator_ids:
                orphans = TripArchive.objects.filter(
                    trip_vehicle__isnull=True
                ).filter(self._old_enough_filter(cutoffs["free"], only_ended)).count()
                self.stdout.write(
                    f"  [orphans, free window] {orphans} archived trip(s) "
                    f"with no vehicle would be deleted"
                )
            self.stdout.write(self.style.WARNING("Dry run - no changes made"))
            return

        total_deleted = 0
        for plan, op_ids in plan_operator_ids.items():
            if not op_ids:
                continue
            qs = TripArchive.objects.filter(
                trip_vehicle__operator_id__in=op_ids
            ).filter(self._old_enough_filter(cutoffs[plan], only_ended))
            total_deleted += self._delete_queryset(
                qs, chunk_size, f"{plan} < {cutoffs[plan].date()}"
            )

        if not options["skip_orphans"] and "free" in plan_operator_ids:
            orphan_qs = TripArchive.objects.filter(
                trip_vehicle__isnull=True
            ).filter(self._old_enough_filter(cutoffs["free"], only_ended))
            total_deleted += self._delete_queryset(
                orphan_qs, chunk_size, f"orphans (free window) < {cutoffs['free'].date()}"
            )

        self.stdout.write(
            self.style.SUCCESS(f"Done. {total_deleted} archived trip(s) deleted.")
        )
