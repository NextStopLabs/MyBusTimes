import json

from django.db import models
from simple_history.models import HistoricalRecords
from dateutil.relativedelta import relativedelta
from fleet.models import fleet
from routes.models import route, duty
from gameData.models import game
from django.utils import timezone
from datetime import timedelta, date, datetime
from main.models import CustomUser
from django.core.exceptions import ValidationError

# Trips may only be logged within this window relative to now:
# up to 1 week in the past and up to 1 calendar month in the future.
TRIP_LOG_MAX_PAST_DAYS = 7
TRIP_LOG_MAX_FUTURE_MONTHS = 1


def trip_log_window(now=None):
    """Return (min_datetime, max_datetime) within which trips may be logged."""
    now = now or timezone.now()
    return (
        now - timedelta(days=TRIP_LOG_MAX_PAST_DAYS),
        now + relativedelta(months=TRIP_LOG_MAX_FUTURE_MONTHS),
    )


def validate_trip_log_date(value, field_name="trip_start_at"):
    """Raise ValidationError if a trip date falls outside the logging window.

    Accepts datetimes (naive values are assumed to be in the current timezone)
    or plain dates. Returns the value unchanged when valid; silently passes
    None through so required-field handling stays with the caller.
    """
    if value is None:
        return value
    now = timezone.now()
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_current_timezone())
        min_dt, max_dt = trip_log_window(now)
        in_window = min_dt <= value <= max_dt
    elif isinstance(value, date):
        min_d = (now - timedelta(days=TRIP_LOG_MAX_PAST_DAYS)).date()
        max_d = (now + relativedelta(months=TRIP_LOG_MAX_FUTURE_MONTHS)).date()
        in_window = min_d <= value <= max_d
    else:
        raise ValidationError({field_name: "Invalid date."})
    if not in_window:
        raise ValidationError({
            field_name: (
                "Trips can only be logged from 1 week ago "
                "up to 1 month in the future."
            )
        })
    return value

def default_tracking_data():
    return {
        "X": 0,
        "Y": 0,
        "heading": 0,
    }

def default_tracking_history():
    return []

class Trip(models.Model):
    trip_id = models.AutoField(primary_key=True)
    trip_display_id = models.CharField(max_length=255, null=True, blank=True)
    trip_vehicle = models.ForeignKey(fleet, on_delete=models.CASCADE)
    trip_route = models.ForeignKey(route, on_delete=models.CASCADE, null=True, blank=True)
    trip_route_num = models.CharField(max_length=255, null=True, blank=True)
    trip_driver = models.ForeignKey(CustomUser, on_delete=models.CASCADE, null=True, blank=True)
    trip_start_location = models.CharField(max_length=255, null=True, blank=True)
    trip_end_location = models.CharField(max_length=255, null=True, blank=True)
    trip_start_at = models.DateTimeField(null=True, blank=True)
    trip_end_at = models.DateTimeField(null=True, blank=True)
    trip_updated_at = models.DateTimeField(auto_now=True, db_index=True)
    trip_ended = models.BooleanField(default=False)
    trip_missed = models.BooleanField(default=False)
    trip_inbound = models.BooleanField(null=True, blank=True)
    trip_board = models.ForeignKey(duty, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["trip_end_at", "trip_updated_at"]),
            models.Index(fields=["trip_start_at", "trip_missed", "trip_vehicle_id"], name="trip_start_missed_vehicle_idx"),
            models.Index(fields=["trip_vehicle", "trip_start_at"], name="trip_vehicle_start_idx"),
            models.Index(fields=["trip_board", "trip_start_at"], name="trip_board_start_idx"),
        ]

    def clean(self):
        super().clean()
        now = timezone.now()
        min_date = now - timedelta(days=365*10)  # 10 years back
        max_date = now + timedelta(days=365*10)  # 10 years forward

        if self.trip_start_at and not (min_date <= self.trip_start_at <= max_date):
            raise ValidationError({'trip_start_at': "Start date must be within 10 years of today."})
        if self.trip_end_at and not (min_date <= self.trip_end_at <= max_date):
            raise ValidationError({'trip_end_at': "End date must be within 10 years of today."})

class ActiveTrip(models.Model):
    trip = models.OneToOneField(Trip, on_delete=models.CASCADE, primary_key=True)
    vehicle = models.ForeignKey(fleet, on_delete=models.CASCADE)
    start_datetime = models.DateTimeField(null=True, blank=True)
    end_datetime = models.DateTimeField(null=True, blank=True, db_index=True)
    starts_at = models.CharField(max_length=255, null=True, blank=True)
    ends_at = models.CharField(max_length=255, null=True, blank=True)
    track_route = models.JSONField(default=dict, blank=True)
    track_timing = models.JSONField(default=dict, blank=True)
    computed_at = models.DateTimeField(auto_now=True)

class TripArchive(models.Model):
    archive_id = models.AutoField(primary_key=True)
    original_trip_id = models.IntegerField()
    trip_display_id = models.CharField(max_length=255, null=True, blank=True)
    trip_vehicle = models.ForeignKey(fleet, on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False)
    trip_route = models.ForeignKey(route, on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False)
    trip_route_num = models.CharField(max_length=255, null=True, blank=True)
    trip_driver = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False)
    trip_start_location = models.CharField(max_length=255, null=True, blank=True)
    trip_end_location = models.CharField(max_length=255, null=True, blank=True)
    trip_start_at = models.DateTimeField(null=True, blank=True)
    trip_end_at = models.DateTimeField(null=True, blank=True)
    trip_updated_at = models.DateTimeField(null=True, blank=True)
    trip_ended = models.BooleanField(default=False)
    trip_missed = models.BooleanField(default=False)
    trip_inbound = models.BooleanField(null=True, blank=True)
    trip_board = models.ForeignKey(duty, on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False)
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['original_trip_id']),
            models.Index(fields=['-trip_end_at']),
            models.Index(fields=['trip_vehicle', 'trip_end_at'], name='triparchive_vehicle_end_idx'),
        ]


class BlockVehicleSwap(models.Model):
    board_id = models.PositiveIntegerField()
    service_date = models.DateField()
    swap_from_trip_id = models.PositiveIntegerField(null=True, blank=True)
    from_vehicle_id = models.PositiveIntegerField(null=True, blank=True)
    to_vehicle_id = models.PositiveIntegerField(null=True, blank=True)
    created_by_id = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["board_id", "service_date"], name="trk_blkswap_board_date_idx"),
        ]

    def __init__(self, *args, **kwargs):
        legacy_fields = {
            "swap_from_trip": "swap_from_trip_id",
            "from_vehicle": "from_vehicle_id",
            "to_vehicle": "to_vehicle_id",
            "created_by": "created_by_id",
        }
        for old_field, id_field in legacy_fields.items():
            if old_field in kwargs and id_field not in kwargs:
                obj = kwargs.pop(old_field)
                kwargs[id_field] = getattr(obj, "pk", obj)
        super().__init__(*args, **kwargs)


class Tracking(models.Model):
    tracking_id = models.AutoField(primary_key=True)
    tracking_vehicle = models.ForeignKey(fleet, on_delete=models.CASCADE)
    tracking_route = models.ForeignKey(route, on_delete=models.CASCADE, null=True, blank=True)
    tracking_trip = models.ForeignKey(Trip, on_delete=models.CASCADE, null=True, blank=True)
    tracking_game = models.ForeignKey(game, on_delete=models.CASCADE, null=True, blank=True)
    tracking_data = models.JSONField(default=default_tracking_data)
    tracking_history_data = models.JSONField(default=default_tracking_history)
    tracking_start_location = models.CharField(max_length=255, null=True, blank=True)
    tracking_end_location = models.CharField(max_length=255, null=True, blank=True)
    tracking_start_at = models.DateTimeField(null=True, blank=True)
    tracking_end_at = models.DateTimeField(null=True, blank=True)
    tracking_updated_at = models.DateTimeField(auto_now=True, db_index=True)
    trip_ended = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        # Parse tracking_data if it's a string
        if isinstance(self.tracking_data, str):
            try:
                tracking_data_dict = json.loads(self.tracking_data)
            except json.JSONDecodeError:
                tracking_data_dict = {}
        else:
            tracking_data_dict = self.tracking_data

        # Get or initialize history list
        history = self.tracking_history_data or []

        # Make a copy of the dict to add timestamp
        record = tracking_data_dict.copy()
        record['timestamp'] = timezone.now().isoformat()

        history.append(record)

        self.tracking_history_data = history

        # Save tracking_data as a string again if needed
        self.tracking_data = tracking_data_dict

        super().save(*args, **kwargs)

    class Meta:
        indexes = [
            models.Index(fields=['tracking_start_at']),
            models.Index(fields=['tracking_vehicle']),
            models.Index(fields=['tracking_route']),
        ]
