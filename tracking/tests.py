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


class LatestTripTestMixin:
    """Shared helpers for the most-recent-trip restore tests."""

    def _vehicle(self, code):
        owner = CustomUser.objects.create_user(username=f"owner_{code}")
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

    def _trip(self, vehicle, start_at, route_num="F", missed=False):
        from tracking.models import Trip

        return Trip.objects.create(
            trip_vehicle=vehicle,
            trip_route_num=route_num,
            trip_start_at=start_at,
            trip_end_at=start_at + timedelta(hours=1),
            trip_ended=True,
            trip_missed=missed,
        )


class ArchiveOldTripsRestoreTests(LatestTripTestMixin, TestCase):
    """archive_old_trips leaves every vehicle its most recent trip.

    A vehicle whose whole history is older than the cutoff would otherwise
    end up with no live trips at all, so its page falls back to the stale
    last-tracked pointer instead of showing its actual most recent trip.
    """

    def test_most_recent_trip_stays_live_after_archiving(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST1")
        old = self._trip(vehicle, timezone.now() - timedelta(days=60))
        newest = self._trip(vehicle, timezone.now() - timedelta(days=40))

        call_command("archive_old_trips", "--days", "14")

        # Both trips were old enough to archive ...
        self.assertEqual(
            TripArchive.objects.filter(trip_vehicle=vehicle).count(), 2
        )
        # ... but the most recent one was put back live, the older one not.
        self.assertTrue(Trip.objects.filter(trip_id=newest.trip_id).exists())
        self.assertFalse(Trip.objects.filter(trip_id=old.trip_id).exists())
        # The archive still holds every trip exactly once (no duplicates).
        self.assertEqual(
            TripArchive.objects.filter(original_trip_id=newest.trip_id).count(),
            1,
        )
        self.assertEqual(
            TripArchive.objects.filter(original_trip_id=old.trip_id).count(),
            1,
        )

    def test_restored_trip_is_the_newest_even_when_missed(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST2")
        operated = self._trip(
            vehicle, timezone.now() - timedelta(days=40), route_num="A"
        )
        missed = self._trip(
            vehicle,
            timezone.now() - timedelta(days=20),
            route_num="B",
            missed=True,
        )

        call_command("archive_old_trips", "--days", "14")

        live = Trip.objects.filter(trip_vehicle=vehicle)
        self.assertEqual(live.count(), 1)
        self.assertEqual(live.get().trip_id, missed.trip_id)
        self.assertFalse(Trip.objects.filter(trip_id=operated.trip_id).exists())

    def test_vehicles_with_live_trips_are_left_alone(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST3")
        archived = self._trip(vehicle, timezone.now() - timedelta(days=60))
        live = self._trip(vehicle, timezone.now() - timedelta(days=1))

        call_command("archive_old_trips", "--days", "14")

        # The recent trip is not old enough to archive, so the vehicle
        # already has a live trip and nothing is restored on top of it.
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 1)
        self.assertTrue(Trip.objects.filter(trip_id=live.trip_id).exists())
        self.assertFalse(Trip.objects.filter(trip_id=archived.trip_id).exists())

    def test_restore_is_idempotent(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST4")
        newest = self._trip(vehicle, timezone.now() - timedelta(days=40))
        self._trip(vehicle, timezone.now() - timedelta(days=60))

        call_command("archive_old_trips", "--days", "14")
        first_live_ids = list(
            Trip.objects.filter(trip_vehicle=vehicle).values_list(
                "trip_id", flat=True
            )
        )
        self.assertEqual(first_live_ids, [newest.trip_id])

        # A second run has nothing new to archive and must not restore
        # anything else or duplicate archive rows.
        call_command("archive_old_trips", "--days", "14")
        self.assertEqual(
            list(
                Trip.objects.filter(trip_vehicle=vehicle).values_list(
                    "trip_id", flat=True
                )
            ),
            first_live_ids,
        )
        self.assertEqual(
            TripArchive.objects.filter(trip_vehicle=vehicle).count(), 2
        )

    def test_rearchived_restored_trip_refreshes_archive_row(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST5")
        newest = self._trip(
            vehicle, timezone.now() - timedelta(days=40), route_num="F"
        )
        self._trip(vehicle, timezone.now() - timedelta(days=60))

        call_command("archive_old_trips", "--days", "14")
        self.assertTrue(Trip.objects.filter(trip_id=newest.trip_id).exists())

        # Edit the restored trip while it is live, then let it be
        # re-archived: the archive row must be refreshed, not duplicated.
        Trip.objects.filter(trip_id=newest.trip_id).update(trip_route_num="X")
        call_command("archive_old_trips", "--days", "14")

        self.assertEqual(
            TripArchive.objects.filter(original_trip_id=newest.trip_id).count(),
            1,
        )
        self.assertEqual(
            TripArchive.objects.get(original_trip_id=newest.trip_id).trip_route_num,
            "X",
        )
        # And the vehicle still ends the run with its most recent trip live.
        self.assertTrue(Trip.objects.filter(trip_id=newest.trip_id).exists())

    def test_dry_run_restores_nothing(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST6")
        self._trip(vehicle, timezone.now() - timedelta(days=40))

        call_command("archive_old_trips", "--days", "14", "--dry-run")

        # Nothing archived, nothing restored.
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 1)
        self.assertEqual(TripArchive.objects.count(), 0)

    def test_skip_restore_leaves_archive_empty_of_live_trips(self):
        from tracking.models import Trip

        vehicle = self._vehicle("RST7")
        self._trip(vehicle, timezone.now() - timedelta(days=40))

        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 0)
        self.assertEqual(TripArchive.objects.count(), 1)

    def test_dangling_vehicle_archive_rows_are_not_restored(self):
        from tracking.models import Trip

        from django.db import connection as _conn

        vehicle = self._vehicle("RST8")
        self._trip(vehicle, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")
        self.assertEqual(TripArchive.objects.filter(trip_vehicle=vehicle).count(), 1)

        # Delete the vehicle with raw SQL so the archive row keeps a
        # dangling trip_vehicle_id (no DB constraint to NULL it).
        with _conn.cursor() as cursor:
            cursor.execute("DELETE FROM fleet_fleet WHERE id = %s", [vehicle.id])

        call_command("archive_old_trips", "--days", "14")

        # No vehicle left to own the trip, so nothing can be restored.
        self.assertEqual(Trip.objects.count(), 0)


class BackfillVehicleLastTripTests(LatestTripTestMixin, TestCase):
    """backfill_vehicle_last_trip repairs vehicles damaged by old runs.

    Same guarantee as the archive-time restore pass, as a standalone
    one-off command for vehicles already left with no live trips.
    """

    def test_backfill_restores_the_most_recent_trip(self):
        from tracking.models import Trip

        vehicle = self._vehicle("BFT1")
        old = self._trip(vehicle, timezone.now() - timedelta(days=60))
        newest = self._trip(vehicle, timezone.now() - timedelta(days=40))

        # Simulate the old behaviour: everything archived, nothing left live.
        call_command("archive_old_trips", "--days", "14", "--skip-restore")
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 0)

        call_command("backfill_vehicle_last_trip")

        self.assertTrue(Trip.objects.filter(trip_id=newest.trip_id).exists())
        self.assertFalse(Trip.objects.filter(trip_id=old.trip_id).exists())
        # Archive rows are untouched - history keeps every trip exactly once.
        self.assertEqual(
            TripArchive.objects.filter(original_trip_id=newest.trip_id).count(),
            1,
        )

    def test_backfill_is_idempotent(self):
        from tracking.models import Trip

        vehicle = self._vehicle("BFT2")
        newest = self._trip(vehicle, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        call_command("backfill_vehicle_last_trip")
        call_command("backfill_vehicle_last_trip")

        self.assertEqual(
            list(
                Trip.objects.filter(trip_vehicle=vehicle).values_list(
                    "trip_id", flat=True
                )
            ),
            [newest.trip_id],
        )
        self.assertEqual(TripArchive.objects.count(), 1)

    def test_backfill_skips_vehicles_with_live_trips(self):
        from tracking.models import Trip

        vehicle_a = self._vehicle("BFT3")
        vehicle_b = self._vehicle("BFT4")
        self._trip(vehicle_a, timezone.now() - timedelta(days=40))
        # Vehicle B still has a live trip - it must not gain a second one.
        live_b = self._trip(vehicle_b, timezone.now() - timedelta(days=1))

        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        call_command("backfill_vehicle_last_trip")

        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle_a).count(), 1)
        self.assertEqual(
            list(
                Trip.objects.filter(trip_vehicle=vehicle_b).values_list(
                    "trip_id", flat=True
                )
            ),
            [live_b.trip_id],
        )

    def test_backfill_dry_run_changes_nothing(self):
        from tracking.models import Trip

        vehicle = self._vehicle("BFT5")
        self._trip(vehicle, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        call_command("backfill_vehicle_last_trip", "--dry-run")

        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 0)

    def test_backfill_scoped_to_specific_vehicle_ids(self):
        from tracking.models import Trip

        vehicle_a = self._vehicle("BFT6")
        vehicle_b = self._vehicle("BFT7")
        self._trip(vehicle_a, timezone.now() - timedelta(days=40))
        self._trip(vehicle_b, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        call_command(
            "backfill_vehicle_last_trip", "--vehicle-ids", str(vehicle_a.id)
        )

        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle_a).count(), 1)
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle_b).count(), 0)

    def test_dry_run_logs_each_pending_vehicle(self):
        from io import StringIO

        from tracking.models import Trip

        vehicle = self._vehicle("BFT8")
        vehicle.fleet_number = "82"
        vehicle.reg = "FX55 VLO"
        vehicle.save()
        newest = self._trip(
            vehicle, timezone.now() - timedelta(days=40), route_num="F"
        )
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        out = StringIO()
        call_command("backfill_vehicle_last_trip", "--dry-run", stdout=out)
        output = out.getvalue()

        self.assertIn(
            "1 vehicle(s) would have their most recent trip restored", output
        )
        self.assertIn(f"vehicle {vehicle.id} (82 - FX55 VLO)", output)
        self.assertIn(f"trip {newest.trip_id}", output)
        self.assertIn("route F", output)
        # Nothing was restored by the dry run.
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 0)
        self.assertNotIn("more not shown", output)

    def test_dry_run_log_list_is_capped(self):
        from io import StringIO

        vehicle_a = self._vehicle("BFT9")
        vehicle_b = self._vehicle("BFA9")
        self._trip(vehicle_a, timezone.now() - timedelta(days=50))
        self._trip(vehicle_b, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        out = StringIO()
        call_command(
            "backfill_vehicle_last_trip",
            "--dry-run", "--list-limit", "1",
            stdout=out,
        )
        output = out.getvalue()

        self.assertIn("2 vehicle(s) would have their most recent trip restored", output)
        self.assertIn("... and 1 more not shown", output)

    def test_live_run_logs_what_is_restored(self):
        from io import StringIO

        from tracking.models import Trip

        vehicle = self._vehicle("BFA1")
        newest = self._trip(vehicle, timezone.now() - timedelta(days=40))
        call_command("archive_old_trips", "--days", "14", "--skip-restore")

        out = StringIO()
        call_command("backfill_vehicle_last_trip", stdout=out)
        output = out.getvalue()

        self.assertIn(f"trip {newest.trip_id}", output)
        self.assertIn(
            "Done. Restored the most recent trip for 1 vehicle(s)", output
        )
        self.assertEqual(Trip.objects.filter(trip_vehicle=vehicle).count(), 1)
