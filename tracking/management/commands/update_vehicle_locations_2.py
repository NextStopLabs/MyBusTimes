import bisect
import math
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from tracking.models import ActiveTrip
from fleet.models import fleet as Fleet


# Single UPDATE...FROM (VALUES ...) per chunk instead of Django's
# CASE-WHEN bulk_update (one huge CASE query per batch). 5k rows per
# statement = ~6-15 round-trips total instead of 76+.
BULK_UPDATE_BATCH_SIZE = 5000

# Stream ActiveTrip JSON rows from the DB in chunks instead of
# materializing everything at once. Keeps peak memory bounded.
ACTIVE_TRIP_CHUNK_SIZE = 2000

# Fleet PK IN-clause chunking: a single id__in=[30k ids] builds a giant
# SQL string and param list. Chunked fetches keep each query fast and let
# Postgres use the PK index cleanly.
VEHICLE_FETCH_CHUNK_SIZE = 5000

# Small-column winner-selection chunking (no JSON, just ids + datetimes).
WINNER_SELECT_CHUNK_SIZE = 5000

FLEET_UPDATE_FIELDS = ("sim_lat", "sim_lon", "sim_heading", "current_trip_id", "updated_at")

# ~5 metres in degrees. Vehicles that moved less than this (and didn't
# change heading meaningfully or swap trips) are skipped.
DEFAULT_MIN_MOVE_DEG = 0.00005
DEFAULT_MIN_HEADING_DEG = 3.0

# Overlap protection must exceed worst-case runtime. The old 55s expired
# while a 293s run was still going, so the next cron doubled DB load.
UPDATE_LOCK_KEY = "update_vehicle_locations_lock"
UPDATE_LOCK_TIMEOUT = 570


def _chunked(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _get_blocked_operator_ids():
    """Resolve tracking_block owners to operator ids once per run."""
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
        parser.add_argument(
            "--shard-index",
            type=int,
            default=0,
            help="Zero-based shard index when splitting work across parallel workers.",
        )
        parser.add_argument(
            "--shard-total",
            type=int,
            default=1,
            help="Total number of shards. vehicle_id %% shard_total == shard_index is processed.",
        )

    def handle(self, *args, **options):
        t0 = time.monotonic()
        shard_index = options.get("shard_index", 0) or 0
        shard_total = options.get("shard_total", 1) or 1
        if shard_total > 1:
            lock_key = f"{UPDATE_LOCK_KEY}:{shard_index}/{shard_total}"
        else:
            lock_key = UPDATE_LOCK_KEY
        # Overlap protection: a second cron firing on top doubles DB load.
        if not cache.add(lock_key, True, timeout=UPDATE_LOCK_TIMEOUT):
            self.stdout.write("Another update run is in progress, skipping.")
            return
        try:
            self._run(*args, **options)
        finally:
            cache.delete(lock_key)
        self.stdout.write(f"(total {time.monotonic() - t0:.1f}s)")

    def _run(self, *args, **options):
        skip_cleanup = options.get("skip_cleanup")
        skip_stale_clear = options.get("skip_stale_clear")
        min_move = options.get("min_move", DEFAULT_MIN_MOVE_DEG)
        min_heading = options.get("min_heading", DEFAULT_MIN_HEADING_DEG)
        shard_index = options.get("shard_index", 0) or 0
        shard_total = options.get("shard_total", 1) or 1
        sharded = shard_total > 1

        try:
            with connection.cursor() as cur:
                cur.execute("SET statement_timeout = 0")
        except Exception:
            pass

        now = timezone.now()
        now_ts = now.timestamp()  # computed once, not per trip
        t = time.monotonic()

        blocked_operator_ids = [] if skip_cleanup else _get_blocked_operator_ids()

        if not skip_cleanup and not sharded:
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

        # --------------------------------------------------------------
        # Phase A: winner selection on SMALL columns only (no JSON).
        # A vehicle can have several overlapping ActiveTrips; the old code
        # fetched + JSON-decoded + computed ALL of them, then appended the
        # same Fleet row to bulk_update 2-3x. Pick one trip per vehicle
        # first, then fetch JSON only for winners.
        # --------------------------------------------------------------
        small_qs = ActiveTrip.objects.values(
            "trip_id", "vehicle_id", "start_datetime", "end_datetime"
        )
        if blocked_operator_ids:
            small_qs = (
                small_qs.exclude(vehicle__operator_id__in=blocked_operator_ids)
                .exclude(vehicle__loan_operator_id__in=blocked_operator_ids)
                .exclude(trip__trip_vehicle__operator_id__in=blocked_operator_ids)
                .exclude(trip__trip_vehicle__loan_operator_id__in=blocked_operator_ids)
            )

        winners = {}  # vehicle_id -> [trip_id, start, end, in_window]
        total_active = 0
        for row in small_qs.iterator(chunk_size=WINNER_SELECT_CHUNK_SIZE):
            total_active += 1
            vid = row["vehicle_id"]
            if vid is None:
                continue
            if sharded and (vid % shard_total) != shard_index:
                continue
            tid = row["trip_id"]
            s = row["start_datetime"]
            e = row["end_datetime"]
            in_win = (s is None or s <= now) and (e is None or e >= now)
            prev = winners.get(vid)
            if prev is None:
                winners[vid] = [tid, s, e, in_win]
                continue
            _, ps, _, pin = prev
            # Prefer in-window trips; among in-window prefer the most
            # recently started (the trip actually being driven); among
            # out-of-window (future) prefer the earliest start (next up).
            if in_win and not pin:
                winners[vid] = [tid, s, e, in_win]
            elif in_win == pin:
                if in_win:
                    # both current: later start wins
                    if s is not None and (ps is None or s > ps):
                        winners[vid] = [tid, s, e, in_win]
                    elif s is None and ps is None and tid > prev[0]:
                        winners[vid] = [tid, s, e, in_win]
                else:
                    # both future/overdue: earlier start wins
                    if s is not None and (ps is None or s < ps):
                        winners[vid] = [tid, s, e, in_win]
                    elif s is None and ps is not None:
                        pass  # keep dated one
                    elif s is None and ps is None and tid < prev[0]:
                        winners[vid] = [tid, s, e, in_win]
        n_vehicles = len(winners)
        self.stdout.write(
            f"active trips: {total_active} vehicles: {n_vehicles} ({time.monotonic() - t:.1f}s)"
        )
        t = time.monotonic()

        if not winners:
            self.stdout.write("No active trips for this shard. Nothing to do.")
            return

        # --------------------------------------------------------------
        # Phase B: fleet fetch for winners only (deduped PKs).
        # --------------------------------------------------------------
        winner_vehicle_ids = list(winners.keys())
        vehicles_by_id = {}
        for chunk in _chunked(winner_vehicle_ids, VEHICLE_FETCH_CHUNK_SIZE):
            for v in Fleet.objects.filter(id__in=chunk).only(
                "id", "sim_lat", "sim_lon", "sim_heading", "current_trip_id", "updated_at"
            ):
                vehicles_by_id[v.id] = v
        self.stdout.write(f"fleet fetch: {len(vehicles_by_id)} ({time.monotonic() - t:.1f}s)")
        t = time.monotonic()

        if not vehicles_by_id and (skip_stale_clear or sharded):
            self.stdout.write("No active trips and nothing to clear. Nothing to do.")
            return

        # --------------------------------------------------------------
        # Phase C: fetch JSON only for winner trips, compute positions.
        # Chunk the IN-list so no single query carries 30k params.
        # --------------------------------------------------------------
        winner_trip_ids = [v[0] for v in winners.values()]
        # trip_id -> vehicle_id for the winners (normally 1:1 here)
        trip_to_vehicle = {tid: vid for vid, (tid, _, _, _) in winners.items()}

        to_update_rows = []  # (vehicle_id, lat, lon, heading, trip_id)
        positioned = 0
        skipped = 0
        unchanged = 0
        total = 0

        # Local bindings: avoid per-row attribute/global lookups (~79k rows).
        _vehicles = vehicles_by_id
        _compute = self.compute_position_from_dicts
        _min_move = min_move
        _min_heading = min_heading

        for id_chunk in _chunked(winner_trip_ids, VEHICLE_FETCH_CHUNK_SIZE):
            qs = ActiveTrip.objects.filter(pk__in=id_chunk).values(
                "trip_id",
                "vehicle_id",
                "start_datetime",
                "end_datetime",
                "track_route",
                "track_timing",
            )
            for r in qs.iterator(chunk_size=ACTIVE_TRIP_CHUNK_SIZE):
                total += 1
                vid = r["vehicle_id"]
                if vid is None:
                    vid = trip_to_vehicle.get(r["trip_id"])
                    if vid is None:
                        continue
                vehicle = _vehicles.get(vid)
                if vehicle is None:
                    continue

                position = _compute(
                    r["track_route"],
                    r["track_timing"],
                    r["start_datetime"],
                    r["end_datetime"],
                    now,
                    now_ts,
                )
                if position is None:
                    skipped += 1
                    continue

                lat, lon, heading = position
                old_lat = vehicle.sim_lat
                old_lon = vehicle.sim_lon
                old_heading = vehicle.sim_heading

                if (
                    old_lat is not None
                    and old_lon is not None
                    and vehicle.current_trip_id == r["trip_id"]
                    and _min_move
                    and abs(lat - old_lat) < _min_move
                    and abs(lon - old_lon) < _min_move
                    and (
                        not _min_heading
                        or old_heading is None
                        or abs((heading - old_heading + 180) % 360 - 180) < _min_heading
                    )
                ):
                    unchanged += 1
                    continue

                vehicle.sim_lat = lat
                vehicle.sim_lon = lon
                vehicle.sim_heading = heading
                vehicle.current_trip_id = r["trip_id"]
                vehicle.updated_at = now
                to_update_rows.append((vid, lat, lon, heading, r["trip_id"]))
                positioned += 1

        self.stdout.write(
            f"computed {total} ({time.monotonic() - t:.1f}s) "
            f"changed={positioned} unchanged={unchanged} skipped={skipped}"
        )
        t = time.monotonic()

        # --------------------------------------------------------------
        # Phase D: stale pointers. Skipped for shards (a shard must not
        # clear another shard's vehicles); the unsharded run or the
        # dedicated Tracking Cleanup job owns this.
        # --------------------------------------------------------------
        cleared = 0
        if not skip_stale_clear and not sharded:
            cleared = Fleet.objects.filter(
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

        # --------------------------------------------------------------
        # Phase E: single UPDATE...FROM (VALUES ...) per 5k chunk.
        # One round-trip per chunk instead of Django's CASE-WHEN per 1k.
        # Falls back to bulk_update on SQLite / unexpected errors.
        # --------------------------------------------------------------
        if to_update_rows:
            updated = self._bulk_update_raw(to_update_rows, now)
            self.stdout.write(f"bulk_update {updated} ({time.monotonic() - t:.1f}s)")

        self.stdout.write(
            self.style.SUCCESS(
                f"Positioned {positioned}, cleared {cleared}, skipped {skipped} "
                f"unchanged {unchanged} of {total} trip(s) [{n_vehicles} vehicles]."
            )
        )

    # ------------------------------------------------------------------
    # Fast bulk write: one UPDATE...FROM per chunk.
    # ------------------------------------------------------------------
    def _bulk_update_raw(self, rows, now):
        """Write (vehicle_id, lat, lon, heading, trip_id) rows efficiently.

        Postgres: single UPDATE...FROM (VALUES ...) per chunk via
        execute_values -- far less parse/planning overhead than Django's
        CASE-WHEN bulk_update. Returns number of rows passed to the DB.
        Falls back to ORM bulk_update (e.g. local SQLite) on any error.
        """
        # rows are already unique per vehicle (winner selection), but guard
        # against any caller passing dupes: last write wins.
        deduped = {}
        for vid, lat, lon, heading, trip_id in rows:
            deduped[vid] = (vid, lat, lon, heading, trip_id, now)
        data = list(deduped.values())
        try:
            from psycopg2.extras import execute_values

            with transaction.atomic():
                with connection.cursor() as cur:
                    for chunk in _chunked(data, BULK_UPDATE_BATCH_SIZE):
                        execute_values(
                            cur,
                            """
                            UPDATE fleet_fleet AS f SET
                                sim_lat = v.lat,
                                sim_lon = v.lon,
                                sim_heading = v.heading,
                                current_trip_id = v.trip,
                                updated_at = v.upd
                            FROM (VALUES %s) AS v(id, lat, lon, heading, trip, upd)
                            WHERE f.id = v.id
                            """,
                            chunk,
                            template="(%s, %s, %s, %s, %s, %s)",
                            page_size=len(chunk),
                        )
            return len(data)
        except Exception:
            # Fallback (SQLite dev, pgbouncer quirks, etc.): ORM bulk_update
            # in larger batches inside one transaction.
            objs = []
            for vid, lat, lon, heading, trip_id, _now in data:
                o = Fleet(id=vid)
                o.sim_lat = lat
                o.sim_lon = lon
                o.sim_heading = heading
                o.current_trip_id = trip_id
                o.updated_at = now
                objs.append(o)
            with transaction.atomic():
                for chunk in _chunked(objs, BULK_UPDATE_BATCH_SIZE):
                    Fleet.objects.bulk_update(chunk, FLEET_UPDATE_FIELDS)
            return len(objs)

    # ------------------------------------------------------------------
    # Position: real distance-along-route, timed against actual
    # scheduled stop times -- not a naive start/end time fraction.
    # Fast path uses the pre-sorted `timeline` embedded by precompute
    # ([[distance_m, epoch_ts], ...]); legacy rows fall back to building
    # + sorting the timeline from track_timing each tick.
    # ------------------------------------------------------------------
    def compute_position_from_dicts(
        self, track_route, track_timing, start, end, now, now_ts
    ):
        coords = None
        cumulative = None
        timeline = None
        if track_route:
            coords = track_route.get("coordinates")
            cumulative = track_route.get("cumulative_distances")
            timeline = track_route.get("timeline")

        if timeline and len(timeline) >= 2 and coords and cumulative:
            try:
                return self._position_from_pretimeline(
                    coords, cumulative, timeline, now_ts
                )
            except Exception:
                pass  # corrupt timeline blob -> fall through to legacy path

        stop_markers = (track_route or {}).get("stops")

        if (
            not coords
            or len(coords) < 2
            or not cumulative
            or not stop_markers
            or not track_timing
        ):
            return self._fallback_time_position_dict(start, end, now, coords)

        # (distance_m, epoch_seconds) pairs -- epoch precomputed at
        # precompute time, so this is pure dict/list access.
        # NOTE: legacy path only; new rows carry a pre-sorted timeline.
        get = track_timing.get
        timeline = []
        append = timeline.append
        for marker in stop_markers:
            timing_entry = get(marker["name"])
            if not timing_entry:
                continue
            ts = timing_entry.get("scheduled_at_ts")
            if ts is None:
                scheduled_at = timing_entry.get("scheduled_at")
                if not scheduled_at:
                    continue
                try:
                    from datetime import datetime

                    ts = datetime.fromisoformat(scheduled_at).timestamp()
                except ValueError:
                    continue
            append((marker["distance_m"], ts))

        if len(timeline) < 2:
            return self._fallback_time_position_dict(start, end, now, coords)

        timeline.sort(key=lambda pair: pair[1])

        if now_ts <= timeline[0][1]:
            target_distance = timeline[0][0]
        elif now_ts >= timeline[-1][1]:
            target_distance = timeline[-1][0]
        else:
            # Binary search on the sorted timestamps instead of a linear
            # scan over every segment.
            ts_list = [p[1] for p in timeline]
            idx = bisect.bisect_right(ts_list, now_ts) - 1
            if idx < 0:
                target_distance = timeline[0][0]
            elif idx >= len(timeline) - 1:
                target_distance = timeline[-1][0]
            else:
                (d0, t0), (d1, t1) = timeline[idx], timeline[idx + 1]
                total_seconds = t1 - t0
                frac = 0.0 if total_seconds <= 0 else (now_ts - t0) / total_seconds
                target_distance = d0 + frac * (d1 - d0)

        return self._position_at_distance(coords, cumulative, target_distance)

    def _position_from_pretimeline(self, coords, cumulative, timeline, now_ts):
        # timeline: [[distance_m, ts], ...] sorted by ts (precompute).
        if now_ts <= timeline[0][1]:
            target_distance = timeline[0][0]
        elif now_ts >= timeline[-1][1]:
            target_distance = timeline[-1][0]
        else:
            lo, hi = 0, len(timeline) - 1
            # Manual bisect over pair-lists (avoids building a ts list).
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if timeline[mid][1] <= now_ts:
                    lo = mid
                else:
                    hi = mid - 1
            d0, t0 = timeline[lo]
            d1, t1 = timeline[lo + 1]
            span = t1 - t0
            frac = 0.0 if span <= 0 else (now_ts - t0) / span
            target_distance = d0 + frac * (d1 - d0)
        return self._position_at_distance(coords, cumulative, target_distance)

    # Backwards-compat shim for any external callers/tests using the old
    # model-instance signature.
    def compute_position(self, active_trip, now, now_ts):
        return self.compute_position_from_dicts(
            active_trip.track_route,
            active_trip.track_timing,
            active_trip.start_datetime,
            active_trip.end_datetime,
            now,
            now_ts,
        )

    def _position_at_distance(self, coords, cumulative, target_distance):
        last = cumulative[-1]
        if target_distance <= 0.0:
            target_distance = 0.0
        elif target_distance >= last:
            target_distance = last

        # O(log n) instead of a linear scan.
        index = bisect.bisect_right(cumulative, target_distance) - 1
        if index < 0:
            index = 0
        elif index > len(cumulative) - 2:
            index = len(cumulative) - 2

        d0, d1 = cumulative[index], cumulative[index + 1]
        seg_len = d1 - d0
        seg_frac = 0.0 if seg_len <= 0 else (target_distance - d0) / seg_len

        c1 = coords[index]
        c2 = coords[index + 1]
        lon1, lat1 = c1[0], c1[1]
        lon2, lat2 = c2[0], c2[1]

        lat = lat1 + (lat2 - lat1) * seg_frac
        lon = lon1 + (lon2 - lon1) * seg_frac
        heading = self._bearing(lat1, lon1, lat2, lon2)

        return lat, lon, heading

    def _fallback_time_position_dict(self, start, end, now, coords):
        if not coords or len(coords) < 2:
            return None
        if not start:
            return None
        if not end or end <= start:
            progress = 0.0
        else:
            progress = (now - start).total_seconds() / (end - start).total_seconds()
        if progress < 0.0:
            progress = 0.0
        elif progress > 1.0:
            progress = 1.0

        n = len(coords)
        index_float = progress * (n - 1)
        index = int(index_float)
        if index > n - 2:
            index = n - 2
        elif index < 0:
            index = 0
        seg_frac = index_float - index

        c1 = coords[index]
        c2 = coords[index + 1]
        lon1, lat1 = c1[0], c1[1]
        lon2, lat2 = c2[0], c2[1]
        lat = lat1 + (lat2 - lat1) * seg_frac
        lon = lon1 + (lon2 - lon1) * seg_frac
        heading = self._bearing(lat1, lon1, lat2, lon2)

        return lat, lon, heading

    def _fallback_time_position(self, active_trip, now, coords):
        return self._fallback_time_position_dict(
            active_trip.start_datetime, active_trip.end_datetime, now, coords
        )

    def _bearing(self, lat1, lon1, lat2, lon2):
        lat1_r = math.radians(lat1)
        lat2_r = math.radians(lat2)
        delta_lon = math.radians(lon2 - lon1)

        x = math.sin(delta_lon) * math.cos(lat2_r)
        y = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(
            lat2_r
        ) * math.cos(delta_lon)

        bearing = math.degrees(math.atan2(x, y))
        return (bearing + 360) % 360
