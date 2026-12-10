from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fleet.models import MBTOperator, fleet
from main.models import CustomUser
from tracking.models import TripArchive


class ArchiveTripsByPlanTests(TestCase):
    def _vehicle_for_plan(self, plan, code):
        owner = CustomUser.objects.create_user(username=f"owner_{code}")
        owner.sub_plan = plan
        owner.save()
        operator = MBTOperator.objects.create(
            operator_name=f"Op {code}",
            operator_code=code,
            owner=owner,
        )
        return fleet.objects.create(
            operator=operator,
            colour="",
            type_details="",
            engine="",
            gearbox="",
            door_amount="",
            branding="",
            name="",
            features={},
            summary="",
        )

    def _archive_row(self, vehicle, age_days, tag):
        now = timezone.now()
        return TripArchive.objects.create(
            original_trip_id=abs(hash(tag)) % 10**9,
            trip_display_id=tag,
            trip_vehicle=vehicle,
            trip_end_at=now - timedelta(days=age_days),
            trip_updated_at=now - timedelta(days=age_days),
        )

    def _exists(self, tag):
        return TripArchive.objects.filter(trip_display_id=tag).exists()

    def test_per_plan_retention(self):
        free_v = self._vehicle_for_plan("free", "FREE1")
        basic_v = self._vehicle_for_plan("basic", "BAS1")
        pro_v = self._vehicle_for_plan("pro", "PRO1")

        # Free: 6 months (~183d). 200d old -> deleted, 100d old -> kept.
        self._archive_row(free_v, 200, "free-old")
        self._archive_row(free_v, 100, "free-new")
        # Basic: 1 year. 400d old -> deleted, 200d old -> kept.
        self._archive_row(basic_v, 400, "basic-old")
        self._archive_row(basic_v, 200, "basic-new")
        # Pro: 5 years. 2000d old -> deleted, 1000d old -> kept.
        self._archive_row(pro_v, 2000, "pro-old")
        self._archive_row(pro_v, 1000, "pro-new")
        # Unattributed rows fall under the Free window.
        self._archive_row(None, 200, "orphan-old")
        self._archive_row(None, 100, "orphan-new")
        # Stale vehicle (row deleted with raw SQL, bypassing Django's
        # SET_NULL collector, so a dangling trip_vehicle_id remains).
        # Also covered by the Free window via the NOT EXISTS branch.
        from django.db import connection as _conn

        stale_v = fleet.objects.create(
            operator=free_v.operator,
            colour="",
            type_details="",
            engine="",
            gearbox="",
            door_amount="",
            branding="",
            name="",
            features={},
            summary="",
        )
        self._archive_row(stale_v, 200, "stale-old")
        stale_id = stale_v.id
        with _conn.cursor() as cursor:
            cursor.execute("DELETE FROM fleet_fleet WHERE id = %s", [stale_id])
        self.assertEqual(
            TripArchive.objects.get(trip_display_id="stale-old").trip_vehicle_id,
            stale_id,
        )

        call_command("archive_trips_by_plan")

        for tag in ("free-old", "basic-old", "pro-old", "orphan-old", "stale-old"):
            self.assertFalse(self._exists(tag), f"{tag} should have been deleted")
        for tag in ("free-new", "basic-new", "pro-new", "orphan-new"):
            self.assertTrue(self._exists(tag), f"{tag} should have been kept")

    def test_dry_run_deletes_nothing(self):
        vehicle = self._vehicle_for_plan("free", "FREE2")
        self._archive_row(vehicle, 200, "dry-old")
        call_command("archive_trips_by_plan", "--dry-run")
        self.assertTrue(self._exists("dry-old"))
