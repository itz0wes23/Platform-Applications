from datetime import UTC, datetime, timedelta
from unittest import TestCase
from uuid import uuid4
from zoneinfo import ZoneInfo

from agent.windows.services.patch_recurrence import execution_id, legacy_windows, occurrences, schedule_deadlines, validate_advanced


class PatchRecurrenceTests(TestCase):
    def window(self, rule, kind="scan", clock="01:30", duration=15, catch_up=0):
        return {
            "id": str(uuid4()), "name": "Maintenance", "kind": kind, "enabled": True, "time": clock,
            "duration_minutes": duration, "catch_up_minutes": catch_up, "recurrence": rule,
        }

    def test_interval_anchor_and_multiple_independent_windows(self):
        start = datetime(2026, 3, 29, tzinfo=UTC)
        windows = [
            self.window({"type": "interval", "hours": 6, "anchor": start.isoformat()}),
            self.window({"type": "weekly", "days": [0, 3]}, "install", duration=90),
            self.window({"type": "daily"}, "install", duration=120),
            self.window({"type": "weekly", "days": [5]}, "patch_reboot"),
            self.window({"type": "weekly", "days": [6]}, "patch_reboot"),
            self.window({"type": "daily"}),
        ]
        validate_advanced({"timezone": "Europe/London", "scope": "software", "windows": windows})
        slots = list(occurrences(windows[0], ZoneInfo("Europe/London"), start, start + timedelta(days=1)))
        self.assertEqual([slot.hour for slot in slots], [0, 6, 12, 18])

    def test_month_end_and_dst(self):
        zone = ZoneInfo("Europe/London")
        start = datetime(2026, 2, 1, tzinfo=UTC)
        end = datetime(2026, 4, 1, tzinfo=UTC)
        window = self.window({"type": "month_day", "day": 31})
        self.assertEqual([slot.astimezone(zone).day for slot in occurrences(window, zone, start, end)], [31])
        window = self.window({"type": "month_weekday", "ordinal": -1, "weekday": 6})
        self.assertEqual([slot.astimezone(zone).day for slot in occurrences(window, zone, start, end)], [22])
        window = self.window({"type": "weekly", "days": [6]})
        slots = list(occurrences(window, zone, datetime(2026, 10, 25, tzinfo=UTC), datetime(2026, 10, 26, tzinfo=UTC)))
        self.assertEqual(slots, [datetime(2026, 10, 25, 0, 30, tzinfo=UTC)])

    def test_midnight_expiry_and_stable_legacy_ids(self):
        window = self.window({"type": "daily"}, "install", "23:30", 90, 30)
        start = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)
        self.assertEqual(schedule_deadlines(window, start), (
            datetime(2026, 12, 2, 1, 0, tzinfo=UTC), datetime(2026, 12, 2, 1, 30, tzinfo=UTC),
        ))
        self.assertEqual(execution_id(window, start), execution_id({**window, "enabled": False, "name": "Edited"}, start))
        legacy = {"schedules": {"scan": {"time": "01:00", "days": [1, 3]}}}
        self.assertEqual(legacy_windows(1, legacy), legacy_windows(1, legacy))
        self.assertNotEqual(legacy_windows(1, legacy), legacy_windows(2, legacy))
