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
"""

from django.db import connection


def _scope_sql(vehicle_ids):
    """Extra WHERE fragment + params to scope to specific vehicles."""
    if vehicle_ids:
        return "  AND a.trip_vehicle_id = ANY(%s)\n", [list(vehicle_ids)]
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
        SELECT DISTINCT ON (a.trip_vehicle_id)
            a.original_trip_id, a.trip_display_id, a.trip_vehicle_id,
            a.trip_route_id, a.trip_route_num, a.trip_driver_id,
            a.trip_start_location, a.trip_end_location, a.trip_start_at,
            a.trip_end_at, a.trip_updated_at, a.trip_ended, a.trip_missed,
            a.trip_inbound, a.trip_board_id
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
        ORDER BY a.trip_vehicle_id, a.trip_start_at DESC NULLS LAST,
                 a.original_trip_id DESC
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, extra_params)
        return cursor.rowcount or 0
