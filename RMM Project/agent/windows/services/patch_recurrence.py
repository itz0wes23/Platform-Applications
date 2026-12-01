"""Shared schema and recurrence for advanced patch schedules."""

from calendar import monthrange
from datetime import UTC, datetime, time, timedelta
from uuid import UUID, NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KINDS = ("scan", "install", "patch_reboot", "scheduled_reboot")
ADVANCED_SCHEMA = 2
GRACE_MINUTES = 15
MAX_CATCH_UP_MINUTES = 1440
MAX_WINDOWS = 32


def legacy_windows(profile_id, configuration):
    return [
        {
            "id": str(uuid5(NAMESPACE_URL, f"homelab-rmm:profile:{profile_id}:{kind}")),
            "name": {"scan": "Detection", "install": "Installation", "patch_reboot": "Patch reboot",
                     "scheduled_reboot": "Independent reboot"}[kind],
            "kind": kind, "enabled": True, "time": slot["time"],
            "duration_minutes": GRACE_MINUTES, "catch_up_minutes": 0,
            "recurrence": {"type": "weekly", "days": slot["days"]},
        }
        for kind, slot in configuration.get("schedules", {}).items()
    ]


def integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def validate_advanced(config):
    if not isinstance(config, dict) or config.get("scope") not in ("security", "software"):
        raise ValueError("Choose an update scope.")
    try:
        ZoneInfo(config["timezone"])
    except (KeyError, ZoneInfoNotFoundError, ValueError, TypeError) as error:
        raise ValueError("Choose a valid IANA time zone.") from error
    windows = config.get("windows")
    if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
        raise ValueError(f"Use at most {MAX_WINDOWS} scheduling windows in a profile.")
    identifiers = set()
    for window in windows:
        try:
            validate_window(window)
            if window["id"] in identifiers:
                raise ValueError("Scheduling window IDs must be unique.")
            identifiers.add(window["id"])
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("A scheduling window is incomplete.") from error


def validate_window(window):
    if str(UUID(window["id"])) != window["id"]:
        raise ValueError("Invalid scheduling window ID.")
    name, kind = window["name"], window["kind"]
    if not isinstance(name, str) or not name.strip() or len(name) > 80 or "\x00" in name or kind not in KINDS:
        raise ValueError("Each window needs a name and a supported action.")
    if type(window["enabled"]) is not bool:
        raise ValueError("Specify whether each window is enabled.")
    if not integer(window["duration_minutes"], 1, 1440) or (
        kind != "install" and window["duration_minutes"] != GRACE_MINUTES
    ):
        raise ValueError("Installation windows must last between 1 and 1440 minutes.")
    if not integer(window["catch_up_minutes"], 0, MAX_CATCH_UP_MINUTES):
        raise ValueError("Catch-up must be between 0 and 1440 minutes.")
    recurrence = window["recurrence"]
    rule = recurrence["type"]
    if rule == "interval":
        if kind != "scan" or not integer(recurrence["hours"], 1, 168):
            raise ValueError("Interval detection must be between 1 and 168 hours.")
        anchor = datetime.fromisoformat(recurrence["anchor"])
        if anchor.tzinfo is None or anchor.utcoffset() != timedelta(0) or anchor.year < 2000:
            raise ValueError("Interval detection needs a UTC anchor.")
        return
    if datetime.strptime(window["time"], "%H:%M").strftime("%H:%M") != window["time"]:
        raise ValueError("Use a 24-hour start time.")
    if rule == "daily":
        return
    if rule == "weekly":
        days = recurrence.get("days")
        if isinstance(days, list) and days and all(integer(day, 0, 6) for day in days) and len(set(days)) == len(days):
            return
    if rule == "month_day" and integer(recurrence.get("day"), 1, 31):
        return
    if rule == "month_weekday" and integer(recurrence.get("weekday"), 0, 6) and (
        integer(recurrence.get("ordinal"), 1, 4) or recurrence.get("ordinal") == -1
    ):
        return
    raise ValueError("Choose the days or dates for the selected recurrence.")


def date_matches(day, rule):
    kind = rule["type"]
    if kind == "daily":
        return True
    if kind == "weekly":
        return day.weekday() in rule["days"]
    if kind == "month_day":
        return day.day == rule["day"]
    if day.weekday() != rule["weekday"]:
        return False
    if rule["ordinal"] == -1:
        return day.day + 7 > monthrange(day.year, day.month)[1]
    return (day.day - 1) // 7 + 1 == rule["ordinal"]


def occurrences(window, zone, start, end):
    """Yield UTC starts in [start, end). Use the first fold and skip DST gaps."""
    if not window["enabled"] or start >= end:
        return
    rule = window["recurrence"]
    if rule["type"] == "interval":
        anchor = datetime.fromisoformat(rule["anchor"]).astimezone(UTC)
        step = timedelta(hours=rule["hours"])
        current = anchor + max(0, (start - anchor) // step) * step
        if current < start:
            current += step
        while current < end:
            yield current
            current += step
        return
    clock = time.fromisoformat(window["time"])
    day = start.astimezone(zone).date()
    last = end.astimezone(zone).date()
    while day <= last:
        if date_matches(day, rule):
            nominal = datetime.combine(day, clock)
            instant = nominal.replace(tzinfo=zone, fold=0).astimezone(UTC)
            if start <= instant < end and instant.astimezone(zone).replace(tzinfo=None) == nominal:
                yield instant
        day += timedelta(days=1)


def schedule_deadlines(window, start):
    end = start + timedelta(minutes=window["duration_minutes"])
    return end, end + timedelta(minutes=window["catch_up_minutes"])


def execution_id(window, start):
    return str(uuid5(UUID(window["id"]), start.astimezone(UTC).isoformat()))


def preview_windows(configuration, start, end):
    zone = ZoneInfo(configuration["timezone"])
    return sorted(
        ((instant, window) for window in configuration["windows"]
         for instant in occurrences(window, zone, start, end)),
        key=lambda row: (row[0], row[1]["id"]),
    )
