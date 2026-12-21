"""Keep each vehicle's most recent trip live in tracking_trip.

Archiving (``archive_old_trips``) removes trips older than the cutoff,
so a vehicle that has not run recently would end up with no live trips
at all - its page then falls back to the stale last-tracked pointer
instead of showing its actual most recent trip.

``restore_newest_trips`` puts each such vehicle's newest archived trip
back into the live table, keeping its original trip_id so a later
re-archive refreshes the archive row instead of duplicating it.
Idempotent: once restored, the vehicle has a live trip and is skipped
on the next run. Vehicles whose row was deleted (dangling
trip_vehicle_id) are skipped too - there is no vehicle left to show a
trip for.

The SQL here is backend-agnostic (PostgreSQL and SQLite): newest-per-
vehicle rows come from ROW_NUMBER() rather than Postgres-only
DISTINCT ON, and IN clauses are built with plain placeholders instead
of ``= ANY(...)``.
"""

from django.db import connection

from .utils import sql_in_placeholders


def _scope_sql(vehicle_ids):
    """Extra WHERE fragment + params to scope to specific vehicles."""
    if vehicle_ids:
        in_sql, in_params = sql_in_placeholders(vehicle_ids)
        return f"  AND a.trip_vehicle_id IN {in_sql}\n", in_params
    return "", []


def _count_vehicles(vehicle_ids):
    extra_sql, extra_params = _scope_sql(vehicle_ids)
    sql = f"""
        SELECT COUNT(*) FROM (
            SELECT DISTINCT a.trip_vehicle_id
            FROM tracking_triparchive a
            WHERE a.trip_vehicle_id IS NOT NULL
              AND a.original_trip_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM fleet_fleet f
                  WHERE f.id = a.trip_vehicle_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM tracking_trip t
                  WHERE t.trip_vehicle_id = a.trip_vehicle_id
              )
              {extra_sql}
        ) vehicles
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, extra_params)
        return cursor.fetchone()[0]


def pending_restores(vehicle_ids=None, limit=None):
    """Preview what ``restore_newest_trips`` would repair, for logging.

    Returns one row per affected vehicle (archive rows but no live
    trips, vehicle still exists) with details of the trip that would be
    restored:

        (vehicle_id, fleet_number, reg, operator_name,
         original_trip_id, trip_display_id, trip_route_num, trip_start_at)

    Rows are ordered by trip start, newest first. Pass ``limit`` to cap
    the number of rows; pass ``vehicle_ids`` to scope to specific
    vehicles.
    """
    from fleet.models import MBTOperator

    extra_sql, extra_params = _scope_sql(vehicle_ids)
    limit_sql, limit_params = ("", [])
    if limit is not None:
        limit_sql, limit_params = " LIMIT %s", [max(0, int(limit))]
    sql = f"""
        SELECT
            vehicle_id, fleet_number, reg, operator_name,
            original_trip_id, trip_display_id, trip_route_num, trip_start_at
        FROM (
            SELECT * FROM (
                SELECT
                    a.trip_vehicle_id AS vehicle_id,
                    f.fleet_number,
                    f.reg,
                    op.operator_name,
                    a.original_trip_id,
                    a.trip_display_id,
                    a.trip_route_num,
                    a.trip_start_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY a.trip_vehicle_id
                        ORDER BY a.trip_start_at DESC NULLS LAST,
                                 a.original_trip_id DESC
                    ) AS rn
                FROM tracking_triparchive a
                JOIN fleet_fleet f ON f.id = a.trip_vehicle_id
                LEFT JOIN {connection.ops.quote_name(MBTOperator._meta.db_table)} op
                    ON op.id = f.operator_id
                WHERE a.trip_vehicle_id IS NOT NULL
                  AND a.original_trip_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM tracking_trip t
                      WHERE t.trip_vehicle_id = a.trip_vehicle_id
                  )
                  {extra_sql}
            ) ranked WHERE rn = 1
        ) pending
        ORDER BY trip_start_at DESC NULLS LAST, vehicle_id
        {limit_sql}
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, extra_params + limit_params)
        return cursor.fetchall()


def _inserted_row_count(cursor):
    """Rows inserted by the last statement, on either backend.

    SQLite's cursor.rowcount is not reliable for INSERT ... SELECT, so
    ask the connection directly via changes().
    """
    if connection.vendor == "postgresql":
        return cursor.rowcount or 0
    cursor.execute("SELECT changes()")
    return cursor.fetchone()[0] or 0


def restore_newest_trips(dry_run=False, vehicle_ids=None):
    """Restore each vehicle's most recent archived trip to the live table.

    Scans TripArchive for vehicles that have archive rows but no live
    trips, and re-inserts the newest archive row per vehicle (by
    trip_start_at, trip_id tie-break) as a live trip with its original
    trip_id. The archive row itself is kept, so history is unchanged and
    the vehicle page and archive page agree.

    Returns the number of trips restored - or that would be restored
    when ``dry_run`` is true. Pass ``vehicle_ids`` to scope the pass to
    specific vehicles; by default every affected vehicle is repaired.
    """
    if dry_run:
        return _count_vehicles(vehicle_ids)
    extra_sql, extra_params = _scope_sql(vehicle_ids)
    sql = f"""
        INSERT INTO tracking_trip (
            trip_id, trip_display_id, trip_vehicle_id, trip_route_id,
            trip_route_num, trip_driver_id, trip_start_location,
            trip_end_location, trip_start_at, trip_end_at,
            trip_updated_at, trip_ended, trip_missed, trip_inbound,
            trip_board_id
        )
        SELECT
            original_trip_id, trip_display_id, vehicle_id, trip_route_id,
            trip_route_num, trip_driver_id, trip_start_location,
            trip_end_location, trip_start_at, trip_end_at,
            trip_updated_at, trip_ended, trip_missed, trip_inbound,
            trip_board_id
        FROM (
            SELECT
                a.original_trip_id,
                a.trip_display_id,
                a.trip_vehicle_id AS vehicle_id,
                a.trip_route_id,
                a.trip_route_num,
                a.trip_driver_id,
                a.trip_start_location,
                a.trip_end_location,
                a.trip_start_at,
                a.trip_end_at,
                a.trip_updated_at,
                a.trip_ended,
                a.trip_missed,
                a.trip_inbound,
                a.trip_board_id,
                ROW_NUMBER() OVER (
                    PARTITION BY a.trip_vehicle_id
                    ORDER BY a.trip_start_at DESC NULLS LAST,
                             a.original_trip_id DESC
                ) AS rn
            FROM tracking_triparchive a
            WHERE a.trip_vehicle_id IS NOT NULL
              AND a.original_trip_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM fleet_fleet f
                  WHERE f.id = a.trip_vehicle_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM tracking_trip t
                  WHERE t.trip_vehicle_id = a.trip_vehicle_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM tracking_trip t2
                  WHERE t2.trip_id = a.original_trip_id
              )
              {extra_sql}
        ) ranked
        WHERE rn = 1
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, extra_params)
        restored = _inserted_row_count(cursor)
    return restored
