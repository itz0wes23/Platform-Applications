from datetime import UTC, datetime

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .models import Customer, Device, PatchAssignment, PatchAuditEvent, PatchProfile, Site
from .patch_profile_views import next_occurrences
from .patch_profiles import deliver_configuration
from .test_patch_profiles import LEGACY_CONFIGURATION


class PatchProfileUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = get_user_model().objects.create_user(username="ui-operator", is_staff=True)
        cls.alpha = Customer.objects.create(name="Alpha")
        cls.beta = Customer.objects.create(name="Beta")
        cls.office = Site.objects.create(customer=cls.alpha, name="Office")
        cls.branch = Site.objects.create(customer=cls.beta, name="Branch")
        cls.server = Device.objects.create(
            hostname="office-server", platform="windows", customer=cls.alpha, site=cls.office, patch_device_class="server",
        )
        cls.workstation = Device.objects.create(
            hostname="office-desktop", platform="windows", customer=cls.alpha, site=cls.office,
        )
        cls.outside = Device.objects.create(hostname="beta-server", platform="windows", customer=cls.beta, site=cls.branch)
        cls.default = PatchProfile.objects.create(name="Default", platforms=["windows"])
        cls.office_profile = PatchProfile.objects.create(
            name="Windows servers", platforms=["windows"], device_classes=["server"], configuration=LEGACY_CONFIGURATION,
        )

    def setUp(self):
        self.client.force_login(self.operator)

    def set_scope(self, customer, site=None):
        value = str(customer.pk) if not site else f"{customer.pk}/{site.pk}"
        response = self.client.post(reverse("change-scope"), {"scope": value, "destination": "patch-profiles"})
        self.assertRedirects(response, reverse("patch-profiles"))

    def test_create_validate_preview_and_duplicate(self):
        url = reverse("patch-profile-new")
        page = self.client.get(url)
        for name in ("General", "Detection", "Installation", "Approvals", "Reboots"):
            self.assertContains(page, name)
        data = {
            "name": "Office laptops", "description": "Scan and install at night", "enabled": "on",
            "device_classes": ["laptop"], "timezone": "Europe/London", "scope": "security",
            "scan": "01:15", "scan_days": [0, 2], "install": "22:00", "install_days": [3, 5],
        }
        invalid = self.client.post(url, {**data, "install_days": []})
        self.assertContains(invalid, "Choose both a time and at least one day")
        preview = self.client.post(url, data)
        self.assertContains(preview, "Profile summary")
        self.assertFalse(PatchProfile.objects.filter(name=data["name"]).exists())
        response = self.client.post(url, {**data, "commit": "yes"})
        profile = PatchProfile.objects.get(name=data["name"])
        self.assertRedirects(response, reverse("patch-profile-edit", args=[profile.pk]))
        self.assertEqual(profile.configuration["schedules"]["install"], {"time": "22:00", "days": [3, 5]})
        self.assertEqual(profile.device_classes, ["laptop"])
        PatchAssignment.objects.create(profile=profile)

        duplicate_url = reverse("patch-profile-duplicate", args=[profile.pk])
        self.assertContains(self.client.get(duplicate_url), "Office laptops copy")
        copy_data = {**data, "name": "North laptops"}
        self.client.post(duplicate_url, copy_data)
        response = self.client.post(duplicate_url, {**copy_data, "commit": "yes"})
        duplicate = PatchProfile.objects.get(name=copy_data["name"])
        self.assertRedirects(response, reverse("patch-profile-edit", args=[duplicate.pk]))
        self.assertEqual(duplicate.configuration, profile.configuration)
        self.assertFalse(PatchAssignment.objects.filter(profile=duplicate).exists())

    def test_edit_and_archive_require_current_preview_and_preserve_assignments(self):
        PatchAssignment.objects.create(profile=self.default)
        rule = PatchAssignment.objects.create(site=self.office, profile=self.office_profile)
        url = reverse("patch-profile-edit", args=[self.office_profile.pk])
        data = {
            "name": self.office_profile.name, "enabled": "on", "device_classes": ["server"],
            "timezone": "Europe/London", "scope": "software", "install": "22:00", "install_days": [6],
        }
        self.assertContains(self.client.get(url), 'value="23:00"')
        preview = self.client.post(url, data)
        self.assertContains(preview, "Confirm unattended installations")
        token = preview.context["review"]["token"]
        response = self.client.post(url, {**data, "review": token})
        self.assertContains(response, "Confirm changes to unattended installations or reboots")
        self.assertRedirects(self.client.post(url, {**data, "review": token, "confirm": "yes"}), url)
        preview = self.client.post(url, {"intent": "archive"})
        self.assertContains(preview, "Confirm archive")
        self.assertIsNone(PatchProfile.objects.get(pk=self.office_profile.pk).archived_at)
        self.assertRedirects(self.client.post(url, {
            "intent": "archive", "review": preview.context["review"]["token"], "archive_at": preview.context["archive_at"],
        }), url)
        rule.refresh_from_db()
        self.assertIsNotNone(rule.profile.archived_at)
        schedules = self.client.get(reverse("device-detail", args=[self.server.pk]), {"tab": "schedules"})
        self.assertContains(schedules, "Profile disabled or archived")
        self.assertContains(schedules, "Site · Office")

    def test_scoped_site_rule_preview_device_override_and_inheritance(self):
        self.set_scope(self.alpha, self.office)
        url = reverse("patch-assignments")
        fields = {"target": f"site:{self.office.pk}", "device_class": "server", "decision": self.office_profile.pk}
        preview = self.client.post(url, fields)
        self.assertContains(preview, "office-server")
        self.assertNotContains(preview, "beta-server")
        token = preview.context["review"]["token"]
        self.assertRedirects(self.client.post(url, {**fields, "review": token, "confirm": "yes"}), url)
        self.assertTrue(PatchAssignment.objects.filter(site=self.office, device_class="server").exists())
        self.assertEqual(self.client.post(url, {**fields, "target": f"site:{self.branch.pk}"}).status_code, 404)
        profile_url = reverse("patch-profile-edit", args=[self.office_profile.pk])
        self.assertContains(self.client.get(profile_url), "Switch to All Customers")
        self.assertEqual(self.client.post(profile_url, {"intent": "archive"}).status_code, 403)

        device_url = reverse("device-patch-assignment", args=[self.server.pk])
        detail = reverse("device-detail", args=[self.server.pk]) + "?tab=schedules"
        for decision, expected in (("disable", "Explicitly disabled"), ("inherit", "Inherited")):
            fields = {"target": f"device:{self.server.pk}", "decision": decision}
            preview = self.client.post(device_url, fields)
            self.assertContains(preview, expected)
            token = preview.context["review"]["token"]
            self.assertRedirects(self.client.post(device_url, {**fields, "review": token, "confirm": "yes"}), detail)
            self.assertContains(self.client.get(detail), expected)

        listing = self.client.get(reverse("patch-profiles"))
        self.assertContains(listing, "Windows servers")
        self.assertContains(listing, "1 inherited")
        self.assertNotContains(listing, "beta-server")

    def test_class_change_previews_inherited_installation(self):
        PatchAssignment.objects.create(site=self.office, device_class="server", profile=self.office_profile)
        url = reverse("device-patch-assignment", args=[self.workstation.pk])
        fields = {"intent": "class", "patch_device_class": "server"}
        preview = self.client.post(url, fields)
        self.assertContains(preview, "Confirm unattended installations")
        token = preview.context["review"]["token"]
        self.assertContains(
            self.client.post(url, {**fields, "review": token}), "Confirm changes to unattended installations or reboots",
        )
        response = self.client.post(url, {**fields, "review": token, "confirm": "yes"})
        self.assertRedirects(response, reverse("device-detail", args=[self.workstation.pk]) + "?tab=schedules")
        self.workstation.refresh_from_db()
        self.assertEqual(self.workstation.patch_device_class, "server")
        self.assertTrue(PatchAuditEvent.objects.filter(action="device_class_changed").exists())

    def test_system_and_customer_rules_use_global_scope_and_keep_device_exceptions(self):
        url = reverse("patch-assignments")
        PatchAssignment.objects.create(device=self.server)
        system = {"target": "system", "decision": self.default.pk}
        preview = self.client.post(url, system)
        self.assertEqual(preview.context["review"]["newly_managed"], 2)
        self.assertEqual(preview.context["review"]["overridden"], 1)
        self.assertRedirects(self.client.post(url, {**system, "review": preview.context["review"]["token"]}), url)

        self.set_scope(self.alpha)
        customer = {"target": f"customer:{self.alpha.pk}", "decision": "disable"}
        preview = self.client.post(url, customer)
        self.assertEqual(preview.context["review"]["newly_unmanaged"], 1)
        self.assertRedirects(self.client.post(url, {**customer, "review": preview.context["review"]["token"]}), url)
        self.assertTrue(PatchAssignment.objects.filter(customer=self.alpha, profile=None).exists())
        self.assertTrue(PatchAssignment.objects.filter(device=self.server, profile=None).exists())
        self.assertEqual(self.client.post(url, system).status_code, 404)
        self.assertEqual(self.client.post(url, {**customer, "target": f"customer:{self.beta.pk}"}).status_code, 404)

    def test_scoped_schedule_inventory_tracks_stale_delivery_and_preserves_filters(self):
        PatchAssignment.objects.create(site=self.office, profile=self.office_profile)
        first = deliver_configuration(self.server.pk, 0, False)
        deliver_configuration(self.server.pk, first["version"], False)
        self.set_scope(self.alpha, self.office)
        url = reverse("patch-schedules")
        page = self.client.get(url, {"profile": self.office_profile.pk, "kind": "install"})
        self.assertContains(page, "office-server")
        self.assertContains(page, "Acknowledged")
        self.assertContains(page, "Application unconfirmed")
        self.assertNotContains(page, "office-desktop")
        self.assertNotContains(page, "beta-server")
        PatchAssignment.objects.create(device=self.server)
        page = self.client.get(url)
        self.assertContains(page, "Change awaiting delivery")
        self.assertContains(page, "Explicitly disabled")
        self.assertNotContains(page, "beta-server")
        self.assertEqual(self.client.get(reverse("run-history"), {"device": self.outside.pk}).status_code, 404)

    def test_phase_two_writes_require_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        self.assertEqual(client.post(reverse("patch-profile-new"), {"commit": "yes"}).status_code, 403)
        self.assertEqual(client.post(reverse("patch-assignments"), {"target": "system"}).status_code, 403)

    def test_forecast_skips_nonexistent_clock_time_and_uses_profile_zone(self):
        config = {"timezone": "Europe/London", "schedules": {"scan": {"time": "01:30", "days": [6]}}}
        next_run = next_occurrences(config, datetime(2026, 3, 29, 0, tzinfo=UTC))["scan"]
        self.assertEqual(next_run.isoformat(), "2026-04-05T01:30:00+01:00")
        self.assertEqual(next_run.tzinfo.key, "Europe/London")
