from django import forms
import json
from datetime import datetime, date
from tracking.models import Trip
from routes.models import timetableEntry, route, serviceUpdate
from fleet.models import fleet, helper, helperPerm, ticket, loan_log_date_window # or whatever your Vehicle model is
from tracking.models import validate_trip_log_date, trip_log_window
from django.forms.widgets import SelectDateWidget
from django_select2.forms import ModelSelect2Widget
from django.contrib.auth.models import User
from django.utils import timezone
from django.core.exceptions import ValidationError
from .models import MBTOperator
from django.contrib import admin
import requests
from datetime import timedelta
from django.conf import settings
from django.db.models import Q

class TripFromTimetableForm(forms.ModelForm):
    trip_route = forms.ModelChoiceField(
        queryset=route.objects.none(), required=True, label="Trip Route"
    )
    trip_vehicle = forms.ModelChoiceField(
        queryset=fleet.objects.none(), required=True, label="Vehicle"
    )
    timetable = forms.ModelChoiceField(
        queryset=timetableEntry.objects.none(), required=True, label="Timetable Entry"
    )
    start_time_choice = forms.ChoiceField(
        required=True, label="Select Trip Time"
    )

    class Meta:
        model = Trip
        fields = ['trip_vehicle', 'trip_route', 'timetable', 'start_time_choice']

    def __init__(self, *args, **kwargs):
        self.debug_info = {"init": {}, "clean": {}}
        self.operator = kwargs.pop('operator', None)
        self.vehicle = kwargs.pop('vehicle', None)
        super().__init__(*args, **kwargs)

        self.debug_info["init"]["operator"] = str(self.operator)
        self.debug_info["init"]["vehicle"] = str(self.vehicle)
        self.debug_info["init"]["data"] = dict(self.data)
        self.debug_info["init"]["instance"] = str(self.instance)

        if self.operator:
            self.fields['trip_route'].queryset = route.objects.filter(route_operators=self.operator)
            self.fields['trip_vehicle'].queryset = fleet.objects.filter(Q(operator=self.operator ) | Q(loan_operator=self.operator))
            self.debug_info["init"]["route_count"] = self.fields['trip_route'].queryset.count()
            self.debug_info["init"]["vehicle_count"] = self.fields['trip_vehicle'].queryset.count()

        if self.vehicle:
            self.initial['trip_vehicle'] = self.vehicle

        route_id = self.data.get('trip_route') or (self.instance.trip_route.id if self.instance.pk else None)
        self.debug_info["init"]["route_id"] = route_id
        if route_id:
            self.fields['timetable'].queryset = timetableEntry.objects.filter(route_id=route_id)
            self.debug_info["init"]["timetable_count"] = self.fields['timetable'].queryset.count()

        timetable_id = self.data.get('timetable') or (self.instance.timetable.id if self.instance.pk else None)
        self.debug_info["init"]["timetable_id"] = timetable_id
        
        if timetable_id:
            try:
                # --- Query timetable directly from database ---
                tt = timetableEntry.objects.get(id=timetable_id)
                
                # Parse stop_times if it's a JSON string
                stop_times = tt.stop_times
                if stop_times is None:
                    raise ValueError("Timetable has no stop_times data")
                if isinstance(stop_times, str):
                    stop_times = json.loads(stop_times)

                # Sort stops by order (if order exists, otherwise keep insertion order)
                ordered_stops = sorted(stop_times.items(), key=lambda x: x[1].get('order', 0))
                stop_keys = [stop[0] for stop in ordered_stops]

                # Use stopname from each stop object
                start_key = stop_keys[0]
                end_key = stop_keys[-1]
                start_stop = stop_times[start_key]["stopname"]
                end_stop = stop_times[end_key]["stopname"]

                start_times = stop_times[start_key]["times"]
                end_times = stop_times[end_key]["times"]

                # Build choices for the dropdown
                choices = []
                for i, start_time in enumerate(start_times):
                    end_time = end_times[i] if i < len(end_times) else None
                    label = f"{start_time} — {start_stop} ➝ {end_stop}"
                    choices.append((start_time, label))

                self.fields["start_time_choice"].choices = choices

                # --- Debug info ---
                self.debug_info["init"].update({
                    "source": "database",
                    "trip_times": start_times,
                    "end_times": end_times,
                    "start_stop": start_stop,
                    "end_stop": end_stop,
                    "choice_count": len(choices)
                })

            except timetableEntry.DoesNotExist:
                err = "Timetable entry not found."
                print("❌", err)
                self.debug_info["init"]["error"] = err
                self.fields["start_time_choice"].choices = []
                self.add_error("timetable", err)
            except (json.JSONDecodeError, KeyError, IndexError) as e:
                err = f"Invalid timetable data: {str(e)}"
                print("❌", err)
                self.debug_info["init"]["error"] = err
                self.fields["start_time_choice"].choices = []
                self.add_error("timetable", err)
            except Exception as e:
                err = f"Error loading timetable details: {type(e).__name__} - {e}"
                print("❌", err)
                self.debug_info["init"]["error"] = err
                self.fields["start_time_choice"].choices = []
                self.add_error("timetable", err)

    def clean(self):
        cleaned_data = super().clean()
        timetable = cleaned_data.get('timetable')
        start_time = cleaned_data.get('start_time_choice')
        trip_vehicle = cleaned_data.get('trip_vehicle')

        if trip_vehicle is not None and getattr(trip_vehicle, 'vor', False):
            raise forms.ValidationError("This vehicle is off the road (VOR) and cannot be logged.")

        self.debug_info["clean"]["timetable"] = str(timetable)
        self.debug_info["clean"]["start_time"] = str(start_time)

        if timetable and start_time:
            try:
                # if times came from the database query, skip timetable-based indexing
                if self.debug_info["init"].get("source") == "database":
                    self.debug_info["clean"]["note"] = "Using database times — skipping timetable indexing"
                    start_stop = self.debug_info["init"].get("start_stop", "Unknown Start")
                    end_stop = self.debug_info["init"].get("end_stop", "Unknown End")
                    start_times = self.debug_info["init"].get("trip_times", [])
                    end_times = self.debug_info["init"].get("end_times", [])
                    start_index = start_times.index(start_time)
                    end_time = end_times[start_index]
                    today = date.today()
                    cleaned_data["trip_start_location"] = start_stop
                    cleaned_data["trip_end_location"] = end_stop
                    start_dt = datetime.strptime(f"{today} {start_time}", "%Y-%m-%d %H:%M")
                    end_dt = datetime.strptime(f"{today} {end_time}", "%Y-%m-%d %H:%M")
                    if end_dt <= start_dt:
                        end_dt += timedelta(days=1)
                    cleaned_data["trip_start_at"] = timezone.make_aware(start_dt)
                    cleaned_data["trip_end_at"] = timezone.make_aware(end_dt)
                    window = loan_log_date_window(trip_vehicle, self.operator) if trip_vehicle else None
                    if window is not None:
                        min_date, max_date = window
                        if min_date is not None and cleaned_data["trip_start_at"].date() < min_date:
                            raise forms.ValidationError(
                                f"This vehicle is on loan and can only be logged from {min_date.isoformat()} (the day it returns to you)."
                            )
                        if max_date is not None and cleaned_data["trip_start_at"].date() > max_date:
                            raise forms.ValidationError(
                                f"This vehicle is on loan and can only be logged up to {max_date.isoformat()} (the day before it is due back)."
                            )
                    return cleaned_data

            except Exception as e:
                err_msg = f"Error processing timetable data: {type(e).__name__} - {e}"
                self.debug_info["clean"]["error"] = err_msg
                raise forms.ValidationError({
                    'timetable': err_msg,
                    '__all__': f"Debug info: {json.dumps(self.debug_info, indent=2)}"
                })

        # If we get a validation error like “Select a valid choice”, show debug info
        if self.errors:
            self.errors['__all__'] = self.errors.get('__all__', []) + [
                f"⚙️ Debug info:\n{json.dumps(self.debug_info, indent=2)}"
            ]

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        cleaned_data = self.cleaned_data

        instance.trip_start_at = cleaned_data.get('trip_start_at')
        instance.trip_end_at = cleaned_data.get('trip_end_at')
        instance.trip_start_location = cleaned_data.get('trip_start_location')
        instance.trip_end_location = cleaned_data.get('trip_end_location')

        if commit:
            instance.save()
        return instance


class ManualTripForm(forms.ModelForm):
    trip_vehicle = forms.ModelChoiceField(
        queryset=fleet.objects.none(), required=True, label="Vehicle"
    )

    trip_route = forms.ModelChoiceField(
        queryset=route.objects.none(), required=False, label="Trip Route"
    )

    class Meta:
        model = Trip
        fields = [
            'trip_vehicle', 'trip_route', 'trip_route_num',
            'trip_start_location', 'trip_end_location',
            'trip_start_at', 'trip_end_at'
        ]
        widgets = {
            'trip_start_at': forms.DateTimeInput(attrs={
                'type': 'datetime-local'
            }),
            'trip_end_at': forms.DateTimeInput(attrs={
                'type': 'datetime-local'
            }),
        }

    def __init__(self, *args, **kwargs):
        self.operator = kwargs.pop('operator', None)
        self.vehicle = kwargs.pop('vehicle', None)
        self.route = kwargs.pop('route', None)

        super().__init__(*args, **kwargs)
        if self.operator:
            self.fields['trip_vehicle'].queryset = fleet.objects.filter(Q(operator=self.operator ) | Q(loan_operator=self.operator))
            self.fields['trip_route'].queryset = route.objects.filter(route_operators=self.operator)

        if self.vehicle:
            self.initial['trip_vehicle'] = self.vehicle

        # Constrain the native date picker to the trip logging window
        # (1 week back, 1 month forward).
        min_dt, max_dt = trip_log_window()
        fmt = "%Y-%m-%dT%H:%M"
        for field_name in ('trip_start_at', 'trip_end_at'):
            self.fields[field_name].widget.attrs.update({
                'min': min_dt.strftime(fmt),
                'max': max_dt.strftime(fmt),
            })

    def clean(self):
        cleaned_data = super().clean()
        trip_start = cleaned_data.get('trip_start_at')
        trip_vehicle = cleaned_data.get('trip_vehicle')
        if trip_vehicle is not None and getattr(trip_vehicle, 'vor', False):
            raise forms.ValidationError("This vehicle is off the road (VOR) and cannot be logged.")
        if trip_start:
            validate_trip_log_date(trip_start)
            window = loan_log_date_window(self.vehicle, self.operator)
            if window is not None:
                min_date, max_date = window
                if min_date is not None and trip_start.date() < min_date:
                    raise forms.ValidationError(
                        f"This vehicle is on loan and can only be logged from {min_date.isoformat()} (the day it returns to you)."
                    )
                if max_date is not None and trip_start.date() > max_date:
                    raise forms.ValidationError(
                        f"This vehicle is on loan and can only be logged up to {max_date.isoformat()} (the day before it is due back)."
                    )
        return cleaned_data

class LevelCheckboxSelectMultiple(forms.CheckboxSelectMultiple):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)

        # Unwrap ModelChoiceIteratorValue if needed
        real_value = value.value if hasattr(value, 'value') else value

        try:
            perm_obj = helperPerm.objects.get(pk=real_value)
            option['attrs']['data-level'] = perm_obj.perms_level
        except helperPerm.DoesNotExist:
            option['attrs']['data-level'] = 0

        return option
    
class OperatorHelperForm(forms.ModelForm):
    class Meta:
        model = helper
        fields = ['helper', 'perms']
        widgets = {
            'helper': forms.Select(attrs={
                'class': 'form-control select2',
                'data-placeholder': 'Search for user...',
            }),
            'perms': LevelCheckboxSelectMultiple,  # use our custom widget
        }
        labels = {
            'helper': 'User',
            'perms': 'Permissions',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['perms'].queryset = helperPerm.objects.all().order_by('perms_level')
        self.fields['helper'].required = True

        if self.instance and self.instance.pk:
            user = self.instance.helper
            self.fields['helper'].choices = [(user.id, user.username)]
        else:
            self.fields['helper'].choices = []

class TicketForm(forms.ModelForm):
    class Meta:
        model = ticket
        fields = [
            'ticket_name',
            'ticket_price',
            'ticket_details',
            'zone',
            'valid_for_days',
            'single_use',
            'name_on_ticketer',
            'colour_on_ticketer',
            'ticket_category',
            'hidden_on_ticketer'
        ]
        widgets = {
            'ticket_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Day Saver'}),
            'ticket_price': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'ticket_details': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'zone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Zone 1'}),
            'valid_for_days': forms.NumberInput(attrs={'class': 'form-control', 'min': 1}),
            'single_use': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'name_on_ticketer': forms.TextInput(attrs={'class': 'form-control'}),
            'colour_on_ticketer': forms.TextInput(attrs={'class': 'form-control', 'type': 'color'}),
            'ticket_category': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Adult'}),
            'hidden_on_ticketer': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

class ServiceUpdateForm(forms.ModelForm):
    effected_route = forms.ModelMultipleChoiceField(
        queryset=route.objects.none(),
        widget=forms.SelectMultiple(attrs={'class': 'form-control select2'})
    )

    start_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )

    update_title = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-control'})
    )
    update_description = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 4, 'class': 'form-control'})
    )

    def __init__(self, *args, **kwargs):
        operator = kwargs.pop('operator', None)
        super().__init__(*args, **kwargs)
        if operator:
            self.fields['effected_route'].queryset = route.objects.filter(route_operators=operator)

    class Meta:
        model = serviceUpdate
        fields = ['effected_route', 'start_date', 'end_date', 'update_title', 'update_description']
