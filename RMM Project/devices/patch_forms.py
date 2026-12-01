from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.conf import settings

from agent.windows.services.patch_recurrence import GRACE_MINUTES, validate_window

from .models import PatchDeviceClass
from .patch_policy import DAYS, SCHEDULES

TABS = (("general", "General"), ("scan", "Detection"), ("install", "Installation"),
        ("approvals", "Approvals"), ("reboots", "Reboots"))


class ProfileForm(forms.Form):
    name = forms.CharField(max_length=120)
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    enabled = forms.BooleanField(required=False, label="Enable this profile")
    device_classes = forms.MultipleChoiceField(
        label="Applicable device classes", choices=PatchDeviceClass.choices, required=False,
        widget=forms.CheckboxSelectMultiple, help_text="Leave all unchecked to include every device class.",
    )
    timezone = forms.CharField(label="Time zone", max_length=64, help_text="Use an IANA name, such as Europe/London.")
    scope = forms.ChoiceField(label="Eligible updates", choices=(
        ("security", "Security updates"), ("software", "All offered software updates"),
    ))

    def __init__(self, *args, profile=None, duplicate=False, **kwargs):
        config = profile.configuration if profile else {}
        initial = {
            "timezone": config.get("timezone", settings.TIME_ZONE), "scope": config.get("scope", "security"),
            "enabled": profile.enabled if profile else True,
        }
        if profile:
            initial.update(
                name=f"{profile.name[:115]} copy" if duplicate else profile.name,
                description=profile.description, device_classes=profile.device_classes,
            )
        super().__init__(*args, initial=initial, **kwargs)
        for kind, label in SCHEDULES.items():
            schedule = config.get("schedules", {}).get(kind, {})
            self.fields[kind] = forms.TimeField(
                label=f"{label} time", required=False, input_formats=["%H:%M"],
                widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
                initial=schedule.get("time"), help_text="Leave blank to disable this schedule.",
            )
            self.fields[f"{kind}_days"] = forms.TypedMultipleChoiceField(
                label=f"{label} days", choices=list(enumerate(DAYS)), coerce=int, required=False,
                widget=forms.CheckboxSelectMultiple, initial=schedule.get("days", []),
            )

    def clean_timezone(self):
        value = self.cleaned_data["timezone"]
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise forms.ValidationError("Enter a valid IANA time zone.") from error
        return value

    def clean(self):
        data = super().clean()
        for kind in SCHEDULES:
            if kind in data and f"{kind}_days" in data and bool(data[kind]) != bool(data[f"{kind}_days"]):
                self.add_error(kind, "Choose both a time and at least one day, or clear both.")
        return data

    def profile_fields(self):
        data = self.cleaned_data
        return {
            **{name: data[name] for name in ("name", "description", "enabled", "device_classes")},
            "platforms": ["windows"],
            "configuration": {
                "timezone": data["timezone"], "scope": data["scope"],
                "schedules": {
                    kind: {"time": data[kind].strftime("%H:%M"), "days": sorted(data[f"{kind}_days"])}
                    for kind in SCHEDULES if data[kind] is not None
                },
            },
        }

    @property
    def sections(self):
        fields = (
            ("name", "description", "enabled", "device_classes", "timezone"),
            ("scan", "scan_days"), ("install", "install_days"), ("scope",),
            ("patch_reboot", "patch_reboot_days", "scheduled_reboot", "scheduled_reboot_days"),
        )
        return [(key, label, [self[name] for name in names]) for (key, label), names in zip(TABS, fields)]


class AssignmentForm(forms.Form):
    target = forms.CharField(max_length=28)
    device_class = forms.ChoiceField(
        choices=[("", "All classes"), *PatchDeviceClass.choices], required=False, label="Device class qualifier",
    )
    decision = forms.CharField(max_length=20, label="Patch management")

    def __init__(self, *args, targets, profiles, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target"].widget = forms.Select(choices=targets, attrs={"data-assignment-target": ""})
        self.fields["device_class"].widget.attrs["data-assignment-class"] = ""
        self.fields["decision"].widget = forms.Select(choices=[
            ("inherit", "Restore inheritance"), ("disable", "Explicitly disable patching"),
            *((str(profile.pk), profile.name) for profile in profiles),
        ])


class DeviceClassForm(forms.Form):
    patch_device_class = forms.ChoiceField(
        label="Device class", choices=[("", "Unclassified"), *PatchDeviceClass.choices], required=False,
    )


class ScheduleWindowForm(forms.Form):
    name = forms.CharField(max_length=80)
    kind = forms.ChoiceField(label="Action", choices=tuple(SCHEDULES.items()))
    enabled = forms.BooleanField(required=False, initial=True)
    repeat = forms.ChoiceField(label="Repeats", choices=(
        ("daily", "Daily"), ("weekly", "Weekly"), ("interval", "Every X hours (detection)"),
        ("month_day", "Monthly · Date"), ("month_weekday", "Monthly · Weekday"),
    ))
    clock = forms.TimeField(
        label="Start time", required=False, input_formats=["%H:%M"],
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
    )
    hours = forms.IntegerField(label="Hours between detections", min_value=1, max_value=168, required=False)
    days = forms.TypedMultipleChoiceField(
        label="Days", choices=list(enumerate(DAYS)), coerce=int, required=False, widget=forms.CheckboxSelectMultiple,
    )
    day = forms.IntegerField(label="Day of month", min_value=1, max_value=31, required=False)
    weekday = forms.TypedChoiceField(
        label="Weekday", choices=list(enumerate(DAYS)), coerce=int, required=False,
    )
    ordinal = forms.TypedChoiceField(label="Occurrence", choices=(
        (1, "First"), (2, "Second"), (3, "Third"), (4, "Fourth"), (-1, "Last"),
    ), coerce=int, required=False)
    duration = forms.IntegerField(label="Duration (minutes)", min_value=1, max_value=1440, initial=60, required=False)
    catch_up = forms.IntegerField(
        label="Catch-up (minutes)", min_value=0, max_value=1440, initial=0, required=False,
        help_text="Use 0 to skip a missed window.",
    )
    window_id = forms.UUIDField(widget=forms.HiddenInput)
    anchor = forms.CharField(max_length=40, widget=forms.HiddenInput)

    def __init__(self, *args, window=None, initial_id, kind="scan", duplicate=False, **kwargs):
        window = window or {}
        recurrence = window.get("recurrence", {})
        initial = {
            "window_id": initial_id,
            "anchor": recurrence.get("anchor") or datetime.now(UTC).replace(microsecond=0).isoformat(),
            "kind": window.get("kind", kind), "name": window.get("name", ""),
            "enabled": window.get("enabled", True), "repeat": recurrence.get("type", "weekly"),
            "clock": window.get("time"), "hours": recurrence.get("hours", 6), "days": recurrence.get("days", []),
            "day": recurrence.get("day", 1), "weekday": recurrence.get("weekday", 0),
            "ordinal": recurrence.get("ordinal", 1), "duration": window.get("duration_minutes", 60),
            "catch_up": window.get("catch_up_minutes", 0),
        }
        if duplicate:
            initial["name"] = f"{initial['name'][:75]} copy"
        super().__init__(*args, initial=initial, **kwargs)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        kind, rule = data["kind"], data["repeat"]
        recurrence = {"type": rule}
        if rule == "interval":
            recurrence.update(hours=data["hours"], anchor=data["anchor"])
        elif rule == "weekly":
            recurrence["days"] = sorted(data["days"])
        elif rule == "month_day":
            recurrence["day"] = data["day"]
        elif rule == "month_weekday":
            recurrence.update(weekday=data["weekday"], ordinal=data["ordinal"])
        window = {
            "id": str(data["window_id"]), "name": data["name"], "kind": kind, "enabled": data["enabled"],
            "time": data["clock"].strftime("%H:%M") if data["clock"] else "",
            "duration_minutes": data["duration"] if kind == "install" else GRACE_MINUTES,
            "catch_up_minutes": data["catch_up"] or 0, "recurrence": recurrence,
        }
        try:
            validate_window(window)
        except (KeyError, ValueError) as error:
            raise forms.ValidationError(str(error)) from error
        data["window"] = window
        return data
