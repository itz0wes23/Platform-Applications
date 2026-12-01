from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.http import Http404
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from agent.windows.services.windows_schedule import WindowsSchedule

from .enrollment import digest
from .models import (
    AgentCredential, Customer, Device, DevicePatchConfiguration, PatchAssignment, PatchAuditEvent, PatchPolicy,
    PatchProfile, ScheduledPatchRun, Site,
)
from .patch_profile_changes import change_assignment, change_profile, create_profile, delete_profile
from .patch_profiles import REMOVE_OVERRIDE, AssignmentTarget, ProfileResolver, deliver_configuration
from .scope import SESSION_KEY

LEGACY_CONFIGURATION = {
    "timezone": "Europe/London", "scope": "security", "schedules": {
        "scan": {"time": "01:00", "days": [0, 3]},
        "install": {"time": "23:00", "days": [5]},
        "patch_reboot": {"time": "02:00", "days": [6]},
        "scheduled_reboot": {"time": "04:00", "days": [2]},
    },
}


def poll(version, secret="patch-agent", *, secure=True, pending=False):
    return Client(enforce_csrf_checks=True).post(
        reverse("agent-patch-policy"), {"version": version, "pending_patch_reboot": pending},
        secure=secure, content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {secret}",
    )


class PatchProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(username="patch-admin", is_staff=True)
        cls.customer = Customer.objects.create(name="North")
        cls.site = Site.objects.create(customer=cls.customer, name="Office")
        cls.other_customer = Customer.objects.create(name="South")
        cls.other_site = Site.objects.create(customer=cls.other_customer, name="Office")
        cls.other_north_site = Site.objects.create(customer=cls.customer, name="Branch")
        cls.device = Device.objects.create(
            hostname="server", platform="windows", patch_device_class="server", customer=cls.customer, site=cls.site,
        )
        cls.workstation = Device.objects.create(
            hostname="desktop", platform="windows", patch_device_class="workstation", customer=cls.customer, site=cls.site,
        )
        cls.system = PatchProfile.objects.create(name="System", platforms=["windows"])
        cls.local = PatchProfile.objects.create(name="Local", platforms=["windows"], configuration=LEGACY_CONFIGURATION)

    def request(self, customer=None, site=None):
        request = RequestFactory().get("/")
        request.user = self.staff
        request.session = {SESSION_KEY: [customer.pk if customer else None, site.pk if site else None]}
        return request

    def resolve(self, device=None):
        device = device or self.device
        device.refresh_from_db()
        return ProfileResolver([device]).resolve(device)

    def test_closest_assignment_wins_and_removing_it_restores_inheritance(self):
        self.assertEqual(self.resolve().status, "unassigned")
        assignments = (
            ("system", PatchAssignment.objects.create(profile=self.system)),
            ("customer", PatchAssignment.objects.create(customer=self.customer, profile=self.local)),
            ("site", PatchAssignment.objects.create(site=self.site, profile=self.system)),
            ("device", PatchAssignment.objects.create(device=self.device, profile=self.local)),
        )
        for level, assignment in reversed(assignments):
            with self.subTest(level=level):
                effective = self.resolve()
                self.assertEqual(effective.source.level, level)
                self.assertEqual(effective.profile_id, assignment.profile_id)
                self.assertEqual(effective.status, "direct" if level == "device" else "inherited")
                assignment.delete()
        self.assertEqual(self.resolve().status, "unassigned")

    def test_class_rule_beats_general_at_same_level_only(self):
        for fields in ({}, {"customer": self.customer}, {"site": self.site}):
            general = PatchAssignment.objects.create(profile=self.system, **fields)
            specific = PatchAssignment.objects.create(profile=self.local, device_class="server", **fields)
            self.assertEqual(self.resolve().profile_id, self.local.pk)
            self.assertEqual(self.resolve(self.workstation).profile_id, self.system.pk)
            if not fields:
                closer = PatchAssignment.objects.create(site=self.site, profile=self.system)
                self.assertEqual(self.resolve().profile_id, self.system.pk)
                closer.delete()
            specific.delete()
            general.delete()

    def test_disabled_archived_and_incompatible_assignments_block_fallback(self):
        PatchAssignment.objects.create(profile=self.system)
        direct = PatchAssignment.objects.create(device=self.device)
        self.assertEqual(self.resolve().status, "explicitly_disabled")
        direct.profile = self.local
        direct.save()
        for fields, expected in (
            ({"enabled": False}, "profile_disabled"),
            ({"enabled": True, "archived_at": timezone.now()}, "profile_disabled"),
            ({"archived_at": None, "device_classes": ["laptop"]}, "excluded"),
            ({"device_classes": [], "platforms": ["macos"]}, "excluded"),
            ({"platforms": ["windows"], "configuration_schema": 2}, "excluded"),
        ):
            with self.subTest(fields=fields):
                PatchProfile.objects.filter(pk=self.local.pk).update(**fields)
                effective = self.resolve()
                self.assertEqual(effective.status, expected)
                self.assertEqual(effective.profile_id, self.local.pk)
                self.assertEqual(effective.configuration, {})
        with self.assertRaises(ProtectedError):
            delete_profile(self.request(), self.local.pk)
        review = change_assignment(self.request(), AssignmentTarget("device", self.device.pk), REMOVE_OVERRIDE)
        change_assignment(self.request(), AssignmentTarget("device", self.device.pk), REMOVE_OVERRIDE, token=review["token"])
        delete_profile(self.request(), self.local.pk)
        self.assertEqual(self.resolve().profile_id, self.system.pk)
        self.assertTrue(PatchAuditEvent.objects.filter(action="profile_deleted", before__id=direct.profile_id).exists())

    def test_preview_shows_overrides_exclusions_and_enablement(self):
        PatchProfile.objects.filter(pk=self.local.pk).update(device_classes=["server"])
        PatchAssignment.objects.create(device=self.workstation)
        laptop = Device.objects.create(hostname="laptop", platform="windows", patch_device_class="laptop", site=self.site, customer=self.customer)
        target = AssignmentTarget("site", self.site.pk)
        review = change_assignment(self.request(self.customer, self.site), target, self.local.pk)
        self.assertEqual((review["newly_managed"], review["overridden"], review["unattended"]), (1, 1, True))
        impacts = {impact.device_id: impact for impact in review["impacts"]}
        self.assertEqual(impacts[self.device.pk].after.status, "inherited")
        self.assertEqual(impacts[self.workstation.pk].after.status, "explicitly_disabled")
        self.assertEqual(impacts[laptop.pk].after.status, "excluded")
        self.assertFalse(PatchAssignment.objects.filter(site=self.site).exists())
        with self.assertRaises(ValidationError):
            change_assignment(self.request(), target, self.local.pk, token=review["token"])
        change_assignment(self.request(), target, self.local.pk, token=review["token"], confirm=True)
        self.assertEqual(self.resolve().profile_id, self.local.pk)
        self.assertEqual(self.resolve(self.workstation).status, "explicitly_disabled")

    def test_stale_assignments_and_removal_that_enables_patching_require_review(self):
        PatchAssignment.objects.create(profile=self.local)
        target = AssignmentTarget("device", self.device.pk)
        preview = change_assignment(self.request(), target, None)
        PatchAssignment.objects.create(device=self.device)
        with self.assertRaises(ValidationError):
            change_assignment(self.request(), target, None, token=preview["token"])
        removal = change_assignment(self.request(), target, REMOVE_OVERRIDE)
        self.assertTrue(removal["unattended"])
        with self.assertRaises(ValidationError):
            change_assignment(self.request(), target, REMOVE_OVERRIDE, token=removal["token"])
        change_assignment(self.request(), target, REMOVE_OVERRIDE, token=removal["token"], confirm=True)
        self.assertEqual(self.resolve().profile_id, self.local.pk)

    def test_shared_edit_and_assignment_writes_are_scoped(self):
        request = self.request(self.customer, self.site)
        outside = Device.objects.create(hostname="outside", platform="windows", customer=self.customer, site=self.other_north_site)
        for target in (
            AssignmentTarget("site", self.other_north_site.pk), AssignmentTarget("site", self.other_site.pk),
            AssignmentTarget("device", outside.pk),
        ):
            with self.subTest(target=target), self.assertRaises(Http404):
                change_assignment(request, target, self.system.pk)
        with self.assertRaises(Http404):
            change_assignment(self.request(self.customer), AssignmentTarget("customer", self.other_customer.pk), None)
        for target in (AssignmentTarget("customer", self.customer.pk), AssignmentTarget("system")):
            with self.subTest(target=target), self.assertRaises(PermissionDenied):
                change_assignment(request, target, None)
        with self.assertRaises(PermissionDenied):
            change_profile(request, self.system.pk, {"name": "Outside"})
        with self.assertRaises(PermissionDenied):
            delete_profile(request, self.system.pk)
        self.assertFalse(PatchAuditEvent.objects.exists())

    def test_profile_validation_and_archival(self):
        request = self.request()
        profile = create_profile(request, name="New", platforms=["windows"])
        with self.assertRaises(ValidationError):
            change_profile(request, profile.pk, {"configuration": {"schedule": "bad"}})
        PatchAssignment.objects.create(profile=self.local)
        PatchAssignment.objects.create(site=self.site, profile=profile)
        fields = {"archived_at": timezone.now()}
        review = change_profile(request, profile.pk, fields)
        self.assertEqual(review["newly_unmanaged"], 2)
        self.assertFalse(review["unattended"])
        change_profile(request, profile.pk, fields, token=review["token"])
        self.assertEqual(self.resolve().status, "profile_disabled")
        self.assertEqual(self.resolve().source.level, "site")
        self.assertTrue(PatchAuditEvent.objects.filter(
            action="profile_created", actor=self.staff, after__id=profile.pk,
        ).exists())

    def test_version_changes_for_profile_switch_edit_and_device_move(self):
        PatchAssignment.objects.create(site=self.site, profile=self.local)
        PatchAssignment.objects.create(site=self.other_site, profile=self.local)
        first = deliver_configuration(self.device.pk, 0, False)
        result = deliver_configuration(self.device.pk, first["version"], False)
        self.assertEqual(first, result)

        self.client.force_login(self.staff)
        self.client.post(reverse("move-device", args=[self.device.pk]), {
            "customer": self.other_customer.pk, "site": self.other_site.pk,
        })
        self.assertEqual(self.resolve().source.pk, self.other_site.pk)
        moved = deliver_configuration(self.device.pk, result["version"], False)
        self.assertEqual(moved["version"], result["version"] + 1)
        self.assertEqual(moved["configuration"], result["configuration"])

        fields = {"configuration": {**LEGACY_CONFIGURATION, "scope": "software"}}
        review = change_profile(self.request(), self.local.pk, fields)
        self.assertTrue(review["unattended"])
        change_profile(self.request(), self.local.pk, fields, token=review["token"], confirm=True)
        modified = deliver_configuration(self.device.pk, moved["version"], False)
        self.assertEqual(modified["version"], moved["version"] + 1)
        self.assertEqual(modified["configuration"]["scope"], "software")
        replacement = PatchProfile.objects.create(name="Replacement", platforms=["windows"], **fields)
        PatchAssignment.objects.filter(site=self.other_site).update(profile=replacement)
        switched = deliver_configuration(self.device.pk, modified["version"], False)
        self.assertEqual(switched["version"], modified["version"] + 1)
        PatchAssignment.objects.create(device=self.device)
        disabled = deliver_configuration(self.device.pk, switched["version"], False)
        self.assertEqual(disabled, {"version": switched["version"] + 1, "configuration": {}})

    def test_legacy_wire_contract_acknowledges_only_issued_configuration(self):
        AgentCredential.objects.create(device=self.device, digest=digest("patch-agent"))
        PatchAssignment.objects.create(profile=self.local)
        self.assertEqual(poll(0, "bad").status_code, 403)
        self.assertEqual(poll(0, secure=False).status_code, 403)
        self.assertEqual(poll(True).status_code, 400)
        first = poll(20).json()
        self.assertEqual(first, {"version": 21, "configuration": LEGACY_CONFIGURATION})
        current = DevicePatchConfiguration.objects.get(device=self.device)
        self.assertEqual(current.delivered_version, 21)
        self.assertIsNone(current.acknowledged_version)
        self.assertEqual(poll(21, pending=True).json(), first)
        current.refresh_from_db()
        self.device.refresh_from_db()
        self.assertEqual(current.acknowledged_version, 21)
        self.assertTrue(self.device.patch_policy_pending_reboot)
        self.assertIsNone(current.applied_version)
        self.assertIsNone(current.applied_at)
        self.client.force_login(self.staff)
        page = self.client.get(reverse("patch-policy"))
        self.assertContains(page, "Last offered v21")
        self.assertContains(page, "Last acknowledged 21")
        self.assertContains(page, "Application unconfirmed")

    def test_legacy_editor_previews_and_preserves_exceptions(self):
        self.client.force_login(self.staff)
        PatchAssignment.objects.create(device=self.workstation, profile=None)
        url = reverse("patch-policy")
        fields = {"scope": "security", "device": [self.device.pk], "install": "22:00", "install_day": [1]}
        rejected = self.client.post(url, {**fields, "device": [self.workstation.pk]})
        self.assertEqual(rejected.status_code, 400)
        first = self.client.post(url, fields)
        self.assertEqual(first.status_code, 200)
        token = first.context["preview"]["token"]
        self.assertFalse(PatchProfile.objects.filter(legacy=True).exists())
        self.assertEqual(self.client.post(url, {**fields, "preview": token}).status_code, 200)
        self.assertRedirects(self.client.post(url, {**fields, "preview": token, "confirm": "yes"}), url)
        self.assertTrue(PatchProfile.objects.filter(legacy=True).exists())
        self.assertEqual(self.resolve(self.workstation).status, "explicitly_disabled")

    def test_legacy_editor_removal_blocks_inherited_unattended_policy(self):
        self.client.force_login(self.staff)
        legacy = PatchProfile.objects.create(legacy=True, name="Legacy", platforms=["windows"])
        PatchAssignment.objects.create(device=self.device, profile=legacy)
        PatchAssignment.objects.create(profile=self.local)
        url = reverse("patch-policy")
        fields = {"scope": "security"}
        preview = self.client.post(url, fields).context["preview"]
        self.assertEqual(preview["newly_unmanaged"], 1)
        self.assertFalse(preview["unattended"])
        self.assertRedirects(self.client.post(url, {**fields, "preview": preview["token"]}), url)
        self.assertEqual(self.resolve().status, "explicitly_disabled")

    def test_unmodified_scheduler_saves_disable_and_restores_it_after_restart(self):
        AgentCredential.objects.create(device=self.device, digest=digest("patch-agent"))
        assignment = PatchAssignment.objects.create(device=self.device, profile=self.local)

        def request(config, endpoint, payload):
            self.assertEqual(endpoint, "patch-policy")
            return poll(payload["version"], pending=payload["pending_patch_reboot"]).json()

        with TemporaryDirectory() as directory, patch(
            "agent.windows.services.windows_schedule.powershell", return_value="12345",
        ):
            scheduler = WindowsSchedule(Path(directory), Mock(), Mock())
            scheduler.sync({}, request)
            first = scheduler.state["policy"]
            self.assertEqual(first["configuration"], LEGACY_CONFIGURATION)
            assignment.profile = None
            assignment.save()
            after_restart = WindowsSchedule(Path(directory), Mock(), Mock())
            self.assertEqual(after_restart.state["policy"], first)
            after_restart.sync({}, request)
            cleared = {"version": first["version"] + 1, "configuration": {}}
            self.assertEqual(after_restart.state["policy"], cleared)
            self.assertEqual(WindowsSchedule(Path(directory), Mock(), Mock()).state["policy"], cleared)


class PatchConfigurationConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_first_delivery_and_reconfiguration(self):
        device = Device.objects.create(hostname="concurrent", platform="windows")
        profile = PatchProfile.objects.create(name="Concurrent", platforms=["windows"], configuration=LEGACY_CONFIGURATION)
        PatchAssignment.objects.create(device=device, profile=profile)

        def race(acknowledged):
            start = Barrier(4, timeout=10)

            def poll_in_thread():
                close_old_connections()
                try:
                    start.wait()
                    return deliver_configuration(device.pk, acknowledged, False)
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=4) as pool:
                return [future.result(timeout=20) for future in [pool.submit(poll_in_thread) for _ in range(4)]]

        self.assertEqual(race(0), [{"version": 1, "configuration": LEGACY_CONFIGURATION}] * 4)
        PatchAssignment.objects.filter(device=device).update(profile=None)
        self.assertEqual(race(1), [{"version": 2, "configuration": {}}] * 4)
        self.assertEqual(DevicePatchConfiguration.objects.filter(device=device).count(), 1)


class LegacyPatchMigrationTests(TransactionTestCase):
    def test_migration_preserves_payload_membership_and_existing_records(self):
        old = ("devices", "0015_customers_and_sites")
        new = ("devices", "0018_patch_schedule_windows")
        executor = MigrationExecutor(connection)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([new]))
        executor.migrate([old])
        apps = executor.loader.project_state([old]).apps
        OldDevice = apps.get_model("devices", "Device")
        selected = OldDevice.objects.create(
            hostname="selected", platform="windows", patch_policy_seen_version=12, patch_policy_pending_reboot=True,
            patch_scan_at=timezone.now(), reboot_status={"windows_update_api": True}, available_updates=[{"test": True}],
        )
        excluded = OldDevice.objects.create(hostname="excluded", platform="windows")
        policy = apps.get_model("devices", "PatchPolicy").objects.create(pk=1, version=12, configuration=LEGACY_CONFIGURATION)
        policy.devices.add(selected)
        agent = apps.get_model("devices", "AgentCredential")
        agent.objects.create(device_id=selected.pk, digest=digest("patch-agent"))
        agent.objects.create(device_id=excluded.pk, digest=digest("excluded-agent"))
        now = timezone.now()
        apps.get_model("devices", "ScheduledPatchRun").objects.create(
            device_id=selected.pk, run_id="history", started_at=now, finished_at=now, kind="install", status="succeeded",
        )
        apps.get_model("devices", "PatchInstallJob").objects.create(device_id=selected.pk, status="succeeded")
        executor = MigrationExecutor(connection)
        executor.migrate([new])

        stored = PatchProfile.objects.get(legacy=True).configuration
        self.assertEqual({key: value for key, value in stored.items() if key != "windows"}, LEGACY_CONFIGURATION)
        self.assertEqual(len(stored["windows"]), len(LEGACY_CONFIGURATION["schedules"]))
        self.assertEqual(list(PatchAssignment.objects.values_list("device_id", flat=True)), [selected.pk])
        self.assertEqual(poll(12, pending=True).json(), {"version": 12, "configuration": LEGACY_CONFIGURATION})
        self.assertEqual(poll(12, "excluded-agent").json(), {"version": 12, "configuration": {}})
        self.assertEqual(list(PatchPolicy.objects.get(pk=1).devices.values_list("pk", flat=True)), [selected.pk])
        self.assertTrue(ScheduledPatchRun.objects.filter(device_id=selected.pk, run_id="history").exists())
        device = Device.objects.get(pk=selected.pk)
        self.assertTrue(device.patch_policy_pending_reboot)
        self.assertEqual(device.patch_scan_at, selected.patch_scan_at)
        self.assertEqual(device.reboot_status, selected.reboot_status)
        self.assertEqual(device.available_updates, selected.available_updates)
        self.assertTrue(device.patch_install_jobs.filter(status="succeeded").exists())
        executor = MigrationExecutor(connection)
        executor.migrate([old])
        historical = executor.loader.project_state([old]).apps
        self.assertEqual(historical.get_model("devices", "PatchPolicy").objects.get(pk=1).version, 12)
        self.assertTrue(historical.get_model("devices", "AgentCredential").objects.filter(device_id=selected.pk).exists())
        MigrationExecutor(connection).migrate([new])
        self.assertEqual(PatchAssignment.objects.get().device_id, selected.pk)
