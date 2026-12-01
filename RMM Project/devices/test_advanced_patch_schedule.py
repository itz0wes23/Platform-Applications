import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from agent.windows.services import advanced_patch_schedule as engine

from .enrollment import digest
from .models import AgentCredential, Customer, Device, DevicePatchConfiguration, PatchAssignment, PatchProfile, ScheduledPatchRun
from .patch_profile_changes import change_profile
from .scope import SESSION_KEY


def patch_window(kind="scan", **fields):
    return {
        "id": str(uuid4()), "kind": kind, "name": kind.capitalize(), "enabled": True, "time": "01:00",
        "duration_minutes": 15, "catch_up_minutes": 0, "recurrence": {"type": "daily"}, **fields,
    }


def advanced_config(*windows):
    return {"timezone": "Europe/London", "scope": "software", "windows": list(windows)}


class AdvancedCapabilityTests(TestCase):
    def setUp(self):
        self.device = Device.objects.create(hostname="old-agent", platform="windows")
        AgentCredential.objects.create(device=self.device, digest=digest("pilot-secret"))
        self.profile = PatchProfile.objects.create(
            name="Pilot", platforms=["windows"],
            configuration={"timezone": "Europe/London", "scope": "security", "schedules": {"scan": {"time": "01:00", "days": [1]}}},
        )
        PatchAssignment.objects.create(device=self.device, profile=self.profile)
        self.request = RequestFactory().get("/")
        self.request.user = get_user_model().objects.create_user(username="patch-staff", is_staff=True)
        self.request.session = {SESSION_KEY: [None, None]}

    def agent_post(self, route, payload):
        return Client().post(reverse(route), payload, secure=True, content_type="application/json",
                             HTTP_AUTHORIZATION="Bearer pilot-secret")

    def poll(self, version=0, **fields):
        return self.agent_post("agent-patch-policy", {"version": version, "pending_patch_reboot": False, **fields})

    def test_promotion_blocks_older_agent_then_offers_and_applies_new_configuration(self):
        old = self.poll().json()
        changes = {"configuration_schema": 2, "configuration": advanced_config(patch_window())}
        preview = change_profile(self.request, self.profile.pk, changes)
        self.assertEqual(preview["upgrade_required"], [self.device])
        with self.assertRaises(ValidationError):
            change_profile(self.request, self.profile.pk, changes, token=preview["token"])
        self.assertEqual(self.poll(old["version"]).json(), old)
        self.poll(old["version"], scheduler_schema=2, applied_version=old["version"])
        preview = change_profile(self.request, self.profile.pk, changes)
        change_profile(self.request, self.profile.pk, changes, token=preview["token"])
        offered = self.poll(old["version"], scheduler_schema=2).json()
        self.assertEqual(offered["configuration"]["schema"], 2)
        self.assertEqual(offered["version"], old["version"] + 1)
        failure = {"version": offered["version"], "message": "Could not activate"}
        self.poll(old["version"], scheduler_schema=2, apply_failure=failure)
        self.assertEqual(DevicePatchConfiguration.objects.get(device=self.device).apply_error, failure["message"])
        self.poll(offered["version"], scheduler_schema=2, applied_version=offered["version"])
        self.assertEqual(DevicePatchConfiguration.objects.get(device=self.device).applied_version, offered["version"])
        self.assertEqual(self.poll(old["version"]).status_code, 409)

    def test_completed_missed_report_is_idempotent_and_has_no_actual_start(self):
        instant = "2026-01-01T01:00:00+00:00"
        window = patch_window()
        report = {
            "schema": 2, "run_id": str(uuid4()), "kind": "scan", "status": "missed",
            "started_at": None, "finished_at": "2026-01-01T02:00:00+00:00", "scheduled_for": instant,
            "configuration_version": 1, "profile_id": self.profile.pk, "window_id": window["id"],
            "result": {"message": "Missed window.", "stages": []},
        }
        for _ in range(2):
            self.assertEqual(self.agent_post("agent-scheduled-run", report).status_code, 200)
        self.assertEqual(ScheduledPatchRun.objects.count(), 1)
        self.assertIsNone(ScheduledPatchRun.objects.get().started_at)

    def test_window_ui_blocks_promotion_and_supports_create_duplicate_disable_delete(self):
        self.client.force_login(self.request.user)
        profile_url = reverse("patch-profile-windows", args=[self.profile.pk])
        self.assertContains(self.client.get(profile_url), "Legacy compatibility")
        review = self.client.post(profile_url, {"intent": "promote"})
        self.assertContains(review, "Agent upgrades required")
        self.assertContains(review, "old-agent")
        self.assertContains(self.client.post(profile_url, {
            "intent": "promote", "review": review.context["review"]["token"],
        }), "Upgrade affected agents or assign them a compatible profile")
        self.poll(scheduler_schema=2)
        review = self.client.post(profile_url, {"intent": "promote"})
        self.assertRedirects(self.client.post(profile_url, {
            "intent": "promote", "review": review.context["review"]["token"],
        }), profile_url)
        self.assertContains(self.client.get(profile_url), "Next seven days")
        self.assertContains(self.client.get(reverse("patch-profile-edit", args=[self.profile.pk])), "View and manage scheduling windows")
        new = reverse("patch-window-new", args=[self.profile.pk])
        self.assertContains(self.client.get(new), "Hours between detections")
        window_id = str(uuid4())
        fields = {
            "window_id": window_id, "anchor": "2026-12-01T12:00:00+00:00", "name": "Friday server updates",
            "kind": "install", "enabled": "on", "repeat": "weekly", "clock": "22:30", "days": [4],
            "duration": 90, "catch_up": 0,
        }
        preview = self.client.post(new, fields)
        self.assertContains(preview, "Confirm unattended installations")
        self.assertRedirects(self.client.post(new, {
            **fields, "review": preview.context["review"]["token"], "confirm": "yes",
        }), profile_url)
        duplicate = reverse("patch-window-duplicate", args=[self.profile.pk, window_id])
        self.assertContains(self.client.get(duplicate), "Friday server updates copy")
        copied = {**fields, "window_id": str(uuid4()), "name": "Disabled copy", "enabled": ""}
        preview = self.client.post(duplicate, copied)
        self.assertRedirects(self.client.post(duplicate, {
            **copied, "review": preview.context["review"]["token"],
        }), profile_url)
        self.assertContains(self.client.get(profile_url), "Disabled copy · Disabled")
        edit = reverse("patch-window-edit", args=[self.profile.pk, window_id])
        preview = self.client.post(edit, {"intent": "delete"})
        self.assertContains(preview, "Delete window")
        self.assertRedirects(self.client.post(edit, {
            "intent": "delete", "review": preview.context["review"]["token"],
        }), profile_url)
        self.profile.refresh_from_db()
        self.assertNotIn(window_id, {window["id"] for window in self.profile.configuration["windows"]})

    def test_location_change_cannot_inherit_unsupported_advanced_profile(self):
        customer = Customer.objects.create(name="Advanced pilot location")
        profile = PatchProfile.objects.create(
            name="Advanced", platforms=["windows"], configuration_schema=2, configuration=advanced_config(patch_window()),
        )
        PatchAssignment.objects.filter(device=self.device).delete()
        PatchAssignment.objects.create(customer=customer, profile=profile)
        self.client.force_login(self.request.user)
        url = reverse("move-device", args=[self.device.pk])
        response = self.client.post(url, {"customer": customer.pk})
        self.assertContains(response, "Upgrade this agent", status_code=409)
        self.device.refresh_from_db()
        self.assertIsNone(self.device.customer_id)
        self.poll(scheduler_schema=2)
        self.assertEqual(self.client.post(url, {"customer": customer.pk}).status_code, 302)


class AdvancedEngineTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.clock = datetime(2026, 12, 1, 0, 59, tzinfo=UTC)
        self.boot = "638000000000000000"
        self.command = Mock(side_effect=self.power_shell)
        for target, replacement in (
            ("now", lambda: self.clock), ("patch_admission", lambda: nullcontext(True)),
            ("legacy.update_lock", lambda: nullcontext(True)), ("legacy.powershell", self.command),
        ):
            context = patch("agent.windows.services.advanced_patch_schedule." + target, replacement)
            context.start()
            self.addCleanup(context.stop)
        self.restart = Mock()
        self.scheduler = engine.AdvancedWindowsSchedule(self.directory, self.restart, Mock())
        self.update_id = str(uuid4())
        self.snapshot = {"updates": [{"update_id": self.update_id, "revision": 1, "title": "Security patch",
                                      "severity": "Important", "categories": []}], "installed": [], "reboot": {}}
        self.scan_error = None

    def power_shell(self, *arguments, timeout):
        if arguments[0] == "-Command":
            return self.boot
        if "scan.ps1" in arguments[1]:
            return json.dumps(self.scan_error or self.snapshot)
        work = Path(arguments[arguments.index("-ScheduledDirectory") + 1])
        if timeout is not None:
            raise AssertionError("Advanced installs must not terminate at the window limit.")
        end = self.clock + timedelta(minutes=20)
        stage = {
            "kind": "installation", "status": "succeeded", "started_at": self.clock.isoformat(),
            "finished_at": end.isoformat(), "update_id": self.update_id, "code": 0,
        }
        self.clock = end
        (work / "stages.jsonl").write_text(json.dumps(stage) + "\n", encoding="utf-8")
        (work / "patch-install-result.json").write_text(json.dumps({
            "results": [{"update_id": self.update_id, "revision": 1, "status": "installed"}], "reboot_required": True,
        }), encoding="utf-8")
        return ""

    def offer(self, *windows, version=1, profile_id=12):
        active = self.scheduler.state.get("advanced_policy") or self.scheduler.state["policy"]
        self.scheduler.apply({
            "version": version,
            "configuration": {"schema": 2, "profile_id": profile_id, "profile_name": "Pilot", **advanced_config(*windows)},
        }, active)

    def reports(self):
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in (self.directory / "patch-report-outbox").glob("*.json")]

    def test_offline_install_scans_records_overrun_and_does_not_replay_after_reassignment(self):
        install, detection = patch_window("install"), patch_window()
        self.offer(install, detection)
        self.clock += timedelta(minutes=1)
        self.scheduler.run_due(Event())
        statuses = {record["kind"]: record for record in self.reports()}
        result = statuses["install"]["result"]
        self.assertTrue(result["maintenance_overrun"])
        self.assertEqual(result["updates_installed"], 1)
        self.assertEqual([stage["kind"] for stage in result["stages"]], [
            "detection", "installation", "reboot_requirement", "post_install_detection",
        ])
        self.scheduler = engine.AdvancedWindowsSchedule(self.directory, self.restart, Mock())
        self.offer({**install, "enabled": False}, detection, version=2)
        self.offer(install, detection, version=3, profile_id=13)
        self.scheduler.run_due(Event())
        self.assertEqual(len(self.reports()), 2)

    def test_scan_failure_records_code_and_never_starts_installer(self):
        self.offer(patch_window("install"))
        self.scan_error = {"error": "WUA unavailable", "error_code": -2145124329}
        self.clock += timedelta(minutes=1)
        self.scheduler.run_due(Event())
        report = self.reports()[0]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["result"]["stages"][0]["code"], -2145124329)
        self.assertEqual(self.command.call_count, 2)

    def test_catch_up_and_patch_reboot_follow_up(self):
        self.offer(patch_window("patch_reboot", catch_up_minutes=30), patch_window())
        self.scheduler.marker.write_text(self.boot, encoding="utf-8")
        self.clock += timedelta(minutes=20)
        self.scheduler.run_due(Event())
        self.restart.assert_called_once()
        self.boot = "638000000000000001"
        self.scheduler = engine.AdvancedWindowsSchedule(self.directory, self.restart, Mock())
        self.scheduler.run_due(Event())
        reports = {item["kind"]: item for item in self.reports()}
        self.assertEqual(reports["scan"]["status"], "missed")
        self.assertEqual(reports["patch_reboot"]["status"], "restarted")
        self.assertEqual(reports["patch_reboot"]["result"]["stages"][-1]["kind"], "post_reboot_detection")

    def test_busy_lifecycle_waits_then_reports_a_miss_without_installing(self):
        self.offer(patch_window("install"))
        self.clock += timedelta(minutes=1)
        with patch.object(engine, "patch_admission", lambda: nullcontext(False)):
            self.scheduler.run_due(Event())
            self.assertEqual(self.reports(), [])
        self.clock += timedelta(minutes=16)
        self.scheduler.run_due(Event())
        self.assertIn("held admission", self.reports()[0]["result"]["message"])
        self.assertEqual(self.command.call_count, 1)

    def test_outbox_retries_and_invalid_apply_keeps_current_schedule(self):
        self.offer(patch_window())
        self.clock += timedelta(minutes=1)
        self.scheduler.run_due(Event())
        def disconnected(*arguments):
            raise OSError("Offline")
        with self.assertRaises(OSError):
            self.scheduler.flush_reports({}, disconnected)
        self.assertEqual(len(self.reports()), 1)
        request = Mock(return_value={"status": "ok"})
        self.scheduler.flush_reports({}, request)
        self.assertEqual(self.reports(), [])
        current = self.scheduler.state["advanced_policy"]
        self.scheduler.apply({"version": 3, "configuration": {
            **current["configuration"], "timezone": "Invalid/Time_Zone",
        }}, current)
        self.assertEqual(self.scheduler.state["advanced_policy"], current)
        self.assertEqual(self.scheduler.state["apply_failure"]["version"], 3)

    def test_interrupted_occurrence_is_reported_without_replaying(self):
        window = patch_window("install")
        self.offer(window)
        self.clock += timedelta(minutes=1)
        self.scheduler.claim(self.scheduler.state["advanced_policy"], window, self.clock, self.clock)
        self.scheduler = engine.AdvancedWindowsSchedule(self.directory, self.restart, Mock())
        self.scheduler.run_due(Event())
        self.scheduler.run_due(Event())
        self.assertEqual([report["status"] for report in self.reports()], ["interrupted"])
        self.assertEqual(self.command.call_count, 2)
