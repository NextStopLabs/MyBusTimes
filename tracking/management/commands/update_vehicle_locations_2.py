import bisect
import math
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from tracking.models import ActiveTrip
from fleet.models import fleet as Fleet


# Fleet updates here only touch small scalar fields (no JSON), so a much
# larger batch than the precompute command's JSON-heavy inserts is safe --
# this just cuts the number of round-trip UPDATE statements.
# Kept at 1000 (not 2000): smaller batches hold row locks for less time,
# so web queries behind pgbouncer wait less per batch at 30-40k scale.
BULK_UPDATE_BATCH_SIZE = 1000

# Stream ActiveTrip rows from the DB in chunks instead of materializing
# all of them (each carrying a track_route/track_timing JSON blob) in
# memory at once. Keeps peak memory bounded at scale.
ACTIVE_TRIP_CHUNK_SIZE = 2000

# Fleet PK IN-clause chunking: a single id__in=[40k ids] builds a huge SQL
# string and a giant param list. Chunked fetches keep each query fast and
# let Postgres use the PK index cleanly.
VEHICLE_FETCH_CHUNK_SIZE = 5000

FLEET_UPDATE_FIELDS = ("sim_lat", "sim_lon", "sim_heading", "current_trip_id", "updated_at")

# ~5 metres in degrees. Vehicles that moved less than this (and didn't
# change heading meaningfully or swap trips) are skipped, which typically
# cuts the 40k-row bulk_update down to 5-10k actually-changed rows.
DEFAULT_MIN_MOVE_DEG = 0.00005
DEFAULT_MIN_HEADING_DEG = 3.0

UPDATE_LOCK_KEY = "update_vehicle_locations_lock"
UPDATE_LOCK_TIMEOUT = 55


def _chunked(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _get_blocked_operator_ids():
    """Resolve tracking_block owners to operator ids once per run.

    The old code joined 4 levels (activetrip -> vehicle -> operator ->
    owner -> tracking_block) on every query. At 40k rows those joins
    seq-scan. A single small query on CustomUser (a handful of blocked
    owners at most) + one on MBTOperator gives indexed FK IN-lists instead.
    Returns [] when nobody is blocked so callers can skip the excludes
    entirely (zero extra cost in the common case).
    """
    from main.models import CustomUser
    from fleet.models import MBTOperator

    try:
        blocked_owner_ids = list(
            CustomUser.objects.filter(tracking_block=True).values_list("id", flat=True)
        )
    except Exception:
        return []
    if not blocked_owner_ids:
        return []
    try:
        return list(
            MBTOperator.objects.filter(owner_id__in=blocked_owner_ids).values_list("id", flat=True)
        )
    except Exception:
        return []


class Command(BaseCommand):
    help = "Update vehicle sim position (lat/lon/heading) and current_trip from ActiveTrip data"

    def add_arguments(self, parser):
        parser.add_argument(
            "--skip-cleanup",
            action="store_true",
            help="Skip tracking-blocked deletes/clears (run these from the 5-min cleanup job instead).",
        )
        parser.add_argument(
            "--skip-stale-clear",
            action="store_true",
            help="Skip clearing stale fleet current_trip pointers.",
        )
        parser.add_argument(
            "--min-move",
            type=float,
            default=DEFAULT_MIN_MOVE_DEG,
            help="Minimum degrees moved to count as changed (default ~5m). 0 disables the check.",
        )
        parser.add_argument(
            "--min-heading",
            type=float,
            default=DEFAULT_MIN_HEADING_DEG,
            help="Minimum heading change in degrees to count as changed. 0 disables.",
        )

    def handle(self, *args, **options):
        t0 = time.monotonic()
        # Overlap protection: at 40k rows a run can approach the 60s tick.
        # A second cron firing on top doubles DB load and deadlocks.
        if not cache.add(UPDATE_LOCK_KEY, True, timeout=UPDATE_LOCK_TIMEOUT):
            self.stdout.write("Another update run is in progress, skipping.")
            return
        try:
            self._run(*args, **options)
        finally:
            cache.delete(UPDATE_LOCK_KEY)
        self.stdout.write(f"(total {time.monotonic() - t0:.1f}s)")

    def _run(self, *args, **options):
        skip_cleanup = options.get("skip_cleanup")
        skip_stale_clear = options.get("skip_stale_clear")
        min_move = options.get("min_move", DEFAULT_MIN_MOVE_DEG)
        min_heading = options.get("min_heading", DEFAULT_MIN_HEADING_DEG)

        # This command streams large JSON blobs (track_route/track_timing) and can
        # easily exceed the 30s statement_timeout enforced for web workers via
        # Django's OPTIONS ("-c statement_timeout=30000"). Disable timeout for
        # this management command so it doesn't get killed mid-iteration.
        try:
            with connection.cursor() as cur:
                cur.execute("SET statement_timeout = 0")
        except Exception:
            pass

        now = timezone.now()
        now_ts = now.timestamp()  # computed once, not per trip
        t = time.monotonic()

        blocked_operator_ids = [] if skip_cleanup else _get_blocked_operator_ids()

        if not skip_cleanup:
            # Tracking opt-out: drop precomputed rows for owners with
            # tracking_block set so their companies are never positioned.
            # Skipped entirely when nobody is blocked (common case).
            if blocked_operator_ids:
                blocked_active_deleted, _ = ActiveTrip.objects.filter(
                    Q(vehicle__operator_id__in=blocked_operator_ids)
                    | Q(vehicle__loan_operator_id__in=blocked_operator_ids)
                    | Q(trip__trip_vehicle__operator_id__in=blocked_operator_ids)
                    | Q(trip__trip_vehicle__loan_operator_id__in=blocked_operator_ids)
                ).delete()
                if blocked_active_deleted:
                    self.stdout.write(
                        f"Removed {blocked_active_deleted} tracking-blocked ActiveTrip row(s)."
                    )

            # Clear any live sim pointers left on tracking-blocked vehicles.
            if blocked_operator_ids:
                Fleet.objects.filter(
                    Q(operator_id__in=blocked_operator_ids)
                    | Q(loan_operator_id__in=blocked_operator_ids)
                ).exclude(
                    Q(sim_lat__isnull=True, sim_lon__isnull=True, current_trip__isnull=True)
                ).update(
                    sim_lat=None,
                    sim_lon=None,
                    sim_heading=None,
                    current_trip=None,
                    updated_at=now,
                )
            self.stdout.write(f"cleanup {time.monotonic() - t:.1f}s")
            t = time.monotonic()

        # Active vehicle ids: integers only (no JSON), one cheap indexed query.
        active_vehicle_ids = list(ActiveTrip.objects.values_list("vehicle_id", flat=True))
        active_id_set = set(active_vehicle_ids)
        self.stdout.write(f"active ids: {len(active_vehicle_ids)} ({time.monotonic() - t:.1f}s)")
        t = time.monotonic()

        # Chunked PK fetches instead of one giant id__in=[40k] OR
        # current_trip__isnull=False (the OR prevented index use and
        # seq-scanned fleet every tick).
        vehicles_by_id = {}
        if active_vehicle_ids:
            for chunk in _chunked(active_vehicle_ids, VEHICLE_FETCH_CHUNK_SIZE):
                for v in Fleet.objects.filter(id__in=chunk).only(
                    "id", "sim_lat", "sim_lon", "sim_heading", "current_trip_id", "updated_at"
                ):
                    vehicles_by_id[v.id] = v
        self.stdout.write(f"fleet fetch: {len(vehicles_by_id)} ({time.monotonic() - t:.1f}s)")
        t = time.monotonic()

        if not vehicles_by_id and skip_stale_clear:
            self.stdout.write("No active trips and nothing to clear. Nothing to do.")
            return

        to_update = []
        positioned = 0
        skipped = 0
        unchanged = 0

        qs = ActiveTrip.objects.only(
            "trip_id", "vehicle_id", "start_datetime", "end_datetime",
            "track_route", "track_timing",
        )
        if blocked_operator_ids:
            qs = qs.exclude(
                vehicle__operator_id__in=blocked_operator_ids
            ).exclude(
                vehicle__loan_operator_id__in=blocked_operator_ids
            ).exclude(
                trip__trip_vehicle__operator_id__in=blocked_operator_ids
            ).exclude(
                trip__trip_vehicle__loan_operator_id__in=blocked_operator_ids
            )
        active_trips = qs.iterator(chunk_size=ACTIVE_TRIP_CHUNK_SIZE)

        total = 0
        for active_trip in active_trips:
            total += 1

            vehicle = vehicles_by_id.get(active_trip.vehicle_id)
            if vehicle is None:
                continue

            position = self.compute_position(active_trip, now, now_ts)
            if position is None:
                skipped += 1
                continue

            lat, lon, heading = position
            old_lat = vehicle.sim_lat
            old_lon = vehicle.sim_lon
            old_heading = vehicle.sim_heading

            # Skip rows that barely moved: at 1-min ticks most buses move
            # metres, and rewriting all 40k rows every run is what bloats
            # fleet, fills WAL and stalls the site behind pgbouncer.
            if (
                old_lat is not None
                and old_lon is not None
                and vehicle.current_trip_id == active_trip.trip_id
                and min_move
                and abs(lat - old_lat) < min_move
                and abs(lon - old_lon) < min_move
                and (
                    not min_heading
                    or old_heading is None
                    or abs((heading - old_heading + 180) % 360 - 180) < min_heading
                )
            ):
                unchanged += 1
                continue

            vehicle.sim_lat = lat
            vehicle.sim_lon = lon
            vehicle.sim_heading = heading
            vehicle.current_trip_id = active_trip.trip_id
            vehicle.updated_at = now
            to_update.append(vehicle)
            positioned += 1

        self.stdout.write(
            f"computed {total} ({time.monotonic() - t:.1f}s) "
            f"changed={positioned} unchanged={unchanged} skipped={skipped}"
        )
        t = time.monotonic()

        # Stale pointers (trip ended, ActiveTrip row deleted) are cleared with
        # a single UPDATE using a subquery -- no Python materialization of
        # 40k ids, no per-row handling.
        cleared = 0
        if not skip_stale_clear:
            cleared, _ = Fleet.objects.filter(
                current_trip__isnull=False
            ).exclude(
                id__in=ActiveTrip.objects.values("vehicle_id")
            ).update(
                sim_lat=None,
                sim_lon=None,
                sim_heading=None,
                current_trip=None,
                updated_at=now,
            )
            self.stdout.write(f"stale clear: {cleared} ({time.monotonic() - t:.1f}s)")
            t = time.monotonic()

        if to_update:
            Fleet.objects.bulk_update(
                to_update, FLEET_UPDATE_FIELDS, batch_size=BULK_UPDATE_BATCH_SIZE
            )
            self.stdout.write(f"bulk_update {len(to_update)} ({time.monotonic() - t:.1f}s)")

        self.stdout.write(
            self.style.SUCCESS(
                f"Positioned {positioned}, cleared {cleared}, skipped {skipped} "
                f"unchanged {unchanged} of {total} active trip(s)."
            )
        )

    # ------------------------------------------------------------------
    # Position: real distance-along-route, timed against actual
    # scheduled stop times -- not a naive start/end time fraction.
    # ------------------------------------------------------------------
    def compute_position(self, active_trip, now, now_ts):
        track_route = active_trip.track_route
        track_timing = active_trip.track_timing

        coords = (track_route or {}).get("coordinates")
        cumulative = (track_route or {}).get("cumulative_distances")
        stop_markers = (track_route or {}).get("stops")

        if not coords or len(coords) < 2 or not cumulative or not stop_markers or not track_timing:
            return self._fallback_time_position(active_trip, now, coords)

        # (distance_m, epoch_seconds) pairs -- epoch already precomputed
        # at precompute time, so this is pure dict/list access, no
        # parsing, no datetime object construction.
        timeline = []
        for marker in stop_markers:
            timing_entry = track_timing.get(marker["name"])
            if not timing_entry:
                continue
            ts = timing_entry.get("scheduled_at_ts")
            if ts is None:
                # older row precomputed before scheduled_at_ts existed --
                # fall back to parsing just this once.
                scheduled_at = timing_entry.get("scheduled_at")
                if not scheduled_at:
                    continue
                try:
                    from datetime import datetime
                    ts = datetime.fromisoformat(scheduled_at).timestamp()
                except ValueError:
                    continue
            timeline.append((marker["distance_m"], ts))

        if len(timeline) < 2:
            return self._fallback_time_position(active_trip, now, coords)

        timeline.sort(key=lambda pair: pair[1])

        if now_ts <= timeline[0][1]:
            target_distance = timeline[0][0]
        elif now_ts >= timeline[-1][1]:
            target_distance = timeline[-1][0]
        else:
            target_distance = None
            for (d0, t0), (d1, t1) in zip(timeline, timeline[1:]):
                if t0 <= now_ts <= t1:
                    total_seconds = t1 - t0
                    frac = 0.0 if total_seconds <= 0 else (now_ts - t0) / total_seconds
                    target_distance = d0 + frac * (d1 - d0)
                    break
            if target_distance is None:
                return self._fallback_time_position(active_trip, now, coords)

        return self._position_at_distance(coords, cumulative, target_distance)

    def _position_at_distance(self, coords, cumulative, target_distance):
        target_distance = max(0.0, min(cumulative[-1], target_distance))

        # O(log n) instead of a linear scan -- matters at this scale,
        # repeated for every trip on every tick.
        index = bisect.bisect_right(cumulative, target_distance) - 1
        index = max(0, min(len(cumulative) - 2, index))

        d0, d1 = cumulative[index], cumulative[index + 1]
        seg_len = d1 - d0
        seg_frac = 0.0 if seg_len <= 0 else (target_distance - d0) / seg_len

        lon1, lat1 = coords[index]
        lon2, lat2 = coords[index + 1]

        lat = lat1 + (lat2 - lat1) * seg_frac
        lon = lon1 + (lon2 - lon1) * seg_frac
        heading = self._bearing(lat1, lon1, lat2, lon2)

        return lat, lon, heading

    def _fallback_time_position(self, active_trip, now, coords):
        if not coords or len(coords) < 2:
            return None

        start = active_trip.start_datetime
        end = active_trip.end_datetime
        if not start:
            return None

        if not end or end <= start:
            progress = 0.0
        else:
            progress = (now - start).total_seconds() / (end - start).total_seconds()
        progress = max(0.0, min(1.0, progress))

        index_float = progress * (len(coords) - 1)
        index = max(0, min(len(coords) - 2, int(index_float)))
        seg_frac = index_float - index

        lon1, lat1 = coords[index]
        lon2, lat2 = coords[index + 1]
        lat = lat1 + (lat2 - lat1) * seg_frac
        lon = lon1 + (lon2 - lon1) * seg_frac
        heading = self._bearing(lat1, lon1, lat2, lon2)

        return lat, lon, heading

    def _bearing(self, lat1, lon1, lat2, lon2):
        lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
        delta_lon = math.radians(lon2 - lon1)

        x = math.sin(delta_lon) * math.cos(lat2_r)
        y = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(delta_lon)

        bearing = math.degrees(math.atan2(x, y))
        return (bearing + 360) % 360
