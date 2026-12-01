from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .enrollment import digest
from .models import (
    AgentCredential, Customer, Device, EnrollmentToken, PatchAssignment, PatchProfile, PatchScanJob, ScheduledPatchRun, Site,
)


class ManagementScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_user(username="operator", is_staff=True)
        cls.member = users.create_user(username="member")
        cls.inactive = users.create_user(username="inactive", is_staff=True, is_active=False)
        cls.alpha = Customer.objects.create(name="Alpha")
        cls.beta = Customer.objects.create(name="Beta")
        cls.office = Site.objects.create(customer=cls.alpha, name="Head Office")
        cls.branch = Site.objects.create(customer=cls.beta, name="Branch")
        cls.office_pc = cls.make_device("office-pc", cls.alpha, cls.office)
        cls.alpha_pc = cls.make_device("alpha-no-site", cls.alpha)
        cls.beta_pc = cls.make_device("beta-pc", cls.beta, cls.branch)
        cls.unassigned = cls.make_device("unassigned-pc")
        cls.office_run = cls.make_run(cls.office_pc)
        cls.beta_run = cls.make_run(cls.beta_pc)

    @staticmethod
    def make_device(hostname, customer=None, site=None):
        return Device.objects.create(
            hostname=hostname, platform=Device.Platform.WINDOWS, customer=customer, site=site,
            agent_version="0.2.35", patch_dispatcher_seen_at=timezone.now(),
        )

    @staticmethod
    def make_run(device):
        now = timezone.now()
        return ScheduledPatchRun.objects.create(
            device=device, run_id="scan-1", started_at=now, finished_at=now, kind="scan", status="succeeded",
        )

    def setUp(self):
        self.client.force_login(self.staff)

    def change_scope(self, **fields):
        return self.client.post(reverse("change-scope"), fields)

    def assert_devices(self, *devices):
        response = self.client.get(reverse("devices"))
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.context["devices"], devices)

    def test_scope_filters_and_persists_across_pages(self):
        self.assert_devices(self.office_pc, self.alpha_pc, self.beta_pc, self.unassigned)
        self.assertRedirects(self.change_scope(customer=self.alpha.pk), reverse("devices"))
        self.assert_devices(self.office_pc, self.alpha_pc)
        self.assertRedirects(self.change_scope(site=self.office.pk, destination="run-history"), reverse("run-history"))
        for _ in range(2):
            history = self.client.get(reverse("run-history"))
            self.assertEqual(list(history.context["runs"]), [self.office_run])
            self.assertContains(history, 'aria-current="page">Patch History')
            self.assertEqual(history.context["shell_scope"].site, self.office)
        directory = self.client.get(reverse("customers"))
        self.assertEqual(list(directory.context["customers"]), [self.alpha])
        self.assertEqual(list(directory.context["shell_sites"]), [self.office])
        self.assertContains(directory, 'aria-current="page">Customers')
        self.assertNotContains(directory, 'aria-current="page">Devices')
        detail = self.client.get(reverse("device-detail", args=[self.office_pc.pk]))
        self.assertContains(detail, 'aria-current="location">Devices')
        self.assert_devices(self.office_pc)

        self.assertRedirects(self.change_scope(customer=self.beta.pk), reverse("devices"))
        self.assertIsNone(self.client.get(reverse("devices")).context["shell_scope"].site)
        self.assert_devices(self.beta_pc)
        self.assertRedirects(self.change_scope(customer=""), reverse("devices"))
        self.assert_devices(self.office_pc, self.alpha_pc, self.beta_pc, self.unassigned)

    def test_stale_site_is_cleared_and_scope_ends_at_sign_out(self):
        empty_site = Site.objects.create(customer=self.alpha, name="Empty")
        self.change_scope(customer=self.alpha.pk, site=empty_site.pk)
        empty_site.delete()
        self.assert_devices(self.office_pc, self.alpha_pc)
        self.assertIsNone(self.client.get(reverse("devices")).context["shell_scope"].site)
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"))
        self.client.force_login(self.staff)
        self.assert_devices(self.office_pc, self.alpha_pc, self.beta_pc, self.unassigned)

    def test_invalid_scope_keeps_the_previous_selection(self):
        self.change_scope(customer=self.alpha.pk)
        self.change_scope(site=self.office.pk)
        for fields in (
            {"customer": "nope"}, {"customer": 2**63}, {"customer": 99999},
            {"site": self.branch.pk}, {"customer": "", "site": self.office.pk},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.change_scope(**fields).status_code, 404)
                self.assert_devices(self.office_pc)
        self.assertRedirects(self.change_scope(customer="", destination="//example.com"), reverse("devices"))

    def test_direct_lookups_and_actions_respect_scope(self):
        self.change_scope(customer=self.alpha.pk, site=self.office.pk)
        for name, pk in (
            ("customer-detail", self.beta.pk), ("device-detail", self.alpha_pc.pk),
            ("device-detail", self.beta_pc.pk), ("scheduled-run", self.beta_run.pk),
        ):
            self.assertEqual(self.client.get(reverse(name, args=[pk])).status_code, 404)
        for name in ("queue-patch-scan", "queue-reboot", "queue-patch-install", "queue-agent-update", "move-device"):
            response = self.client.post(reverse(name, args=[self.beta_pc.pk]), {"mode": "force"}, secure=True)
            self.assertEqual(response.status_code, 404, name)
        response = self.client.post(reverse("queue-bulk-patch-scan"), {
            "device": [self.office_pc.pk, self.alpha_pc.pk, self.beta_pc.pk],
        })
        self.assertContains(response, "Device is unavailable.", count=2)
        self.assertEqual(list(PatchScanJob.objects.values_list("device_id", flat=True)), [self.office_pc.pk])

    def test_scoped_schedules_cannot_replace_system_assignments(self):
        profile = PatchProfile.objects.create(name="Legacy", legacy=True, platforms=["windows"])
        for device in (self.office_pc, self.beta_pc):
            PatchAssignment.objects.create(device=device, profile=profile)
        self.change_scope(customer=self.alpha.pk, site=self.office.pk)
        url = reverse("patch-policy")
        page = self.client.get(url)
        self.assertEqual(list(page.context["devices"]), [self.office_pc])
        self.assertTrue(page.context["read_only"])
        self.assertEqual(self.client.post(url, {"scope": "security"}).status_code, 403)
        self.assertCountEqual(
            PatchAssignment.objects.filter(profile=profile).values_list("device_id", flat=True),
            [self.office_pc.pk, self.beta_pc.pk],
        )
        self.change_scope(customer="")
        fields = {"scope": "security", "device": [self.beta_pc.pk]}
        preview = self.client.post(url, fields).context["preview"]
        self.assertEqual(preview["newly_unmanaged"], 1)
        self.assertRedirects(self.client.post(url, {**fields, "preview": preview["token"]}), url)
        self.assertEqual(list(PatchAssignment.objects.filter(profile=profile).values_list("device_id", flat=True)), [self.beta_pc.pk])

    def test_enrollment_and_agent_check_in_keep_existing_boundaries(self):
        self.change_scope(customer=self.alpha.pk, site=self.office.pk)
        url = reverse("customer-detail", args=[self.alpha.pk])
        self.assertEqual(self.client.post(url, {"action": "token", "site": self.branch.pk}, secure=True).status_code, 404)
        self.assertFalse(EnrollmentToken.objects.exists())
        response = self.client.post(url, {"action": "token", "site": self.office.pk}, secure=True)
        secret = response.context["token"]
        token = EnrollmentToken.objects.get(digest=digest(secret))
        self.assertEqual((token.customer, token.site), (self.alpha, self.office))

        agent = Client()
        url = reverse("agent-enroll")
        enrollment = {"hostname": "new-pc", "os_version": "test", "agent_version": "0.2.35"}
        response = agent.post(url, enrollment, content_type="application/json", secure=True,
                              HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 201)
        device = Device.objects.get(pk=response.json()["device_id"])
        self.assertEqual((device.customer, device.site), (self.alpha, self.office))
        response = agent.post(url, enrollment, content_type="application/json", secure=True,
                              HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 401)

        AgentCredential.objects.create(device=self.beta_pc, digest=digest("test-credential"))
        data = {"hostname": "beta-renamed", "os_version": "test", "agent_version": "0.2.35"}
        url = reverse("agent-check-in")
        self.assertEqual(self.client.post(url, data, content_type="application/json", secure=True).status_code, 401)
        response = self.client.post(url, data, content_type="application/json", secure=True,
                                    HTTP_AUTHORIZATION="Bearer test-credential")
        self.assertEqual(response.status_code, 200)
        self.beta_pc.refresh_from_db()
        self.assertEqual(self.beta_pc.hostname, "beta-renamed")

    def test_legacy_device_links_and_location_changes(self):
        url = reverse("devices")
        response = self.client.get(url, {"customer": self.alpha.pk, "site": self.office.pk})
        self.assertEqual(list(response.context["devices"]), [self.office_pc])
        self.assertEqual(self.client.get(url, {"customer": self.alpha.pk, "site": self.branch.pk}).status_code, 404)
        self.change_scope(customer=self.alpha.pk, site=self.office.pk)
        move = reverse("move-device", args=[self.office_pc.pk])
        self.assertEqual(self.client.post(move, {"customer": self.alpha.pk, "site": self.branch.pk}).status_code, 400)
        self.assertRedirects(self.client.post(move, {"customer": self.beta.pk, "site": self.branch.pk}), url)
        self.office_pc.refresh_from_db()
        self.assertEqual((self.office_pc.customer, self.office_pc.site), (self.beta, self.branch))
        self.assert_devices()

    def test_staff_requirement_and_csrf_are_preserved(self):
        endpoints = (
            ("get", "devices", []), ("get", "customers", []),
            ("get", "device-detail", [self.office_pc.pk]), ("get", "agent-downloads", []),
            ("get", "patch-policy", []), ("get", "run-history", []),
            ("post", "change-scope", []), ("post", "queue-bulk-patch-scan", []),
        )
        for user in (None, self.member, self.inactive):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for method, name, args in endpoints:
                with self.subTest(user=user, endpoint=name):
                    response = getattr(self.client, method)(reverse(name, args=args))
                    self.assertTrue(response.url.startswith(reverse("login") + "?next="))

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        url = reverse("change-scope")
        self.assertEqual(client.get(url).status_code, 405)
        self.assertEqual(client.post(url, {"customer": self.alpha.pk}).status_code, 403)
        client.get(reverse("devices"))
        token = client.cookies["csrftoken"].value
        self.assertRedirects(client.post(url, {"customer": self.alpha.pk}, HTTP_X_CSRFTOKEN=token), reverse("devices"))


    def test_selector_renders_hierarchy_and_selected_scope(self):
        response = self.client.get(reverse("devices"))
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, 'id="organisation-search"')
        self.assertContains(response, f'value="{self.alpha.pk}/{self.office.pk}"')
        self.assertContains(response, f'value="{self.beta.pk}/{self.branch.pk}"')
        self.assertNotContains(response, 'aria-label="Apply customer"')

        response = self.client.post(reverse("change-scope"), {
            "scope": f"{self.alpha.pk}/{self.office.pk}",
        }, follow=True)
        self.assertContains(response, f'value="{self.alpha.pk}/{self.office.pk}" data-site="Head Office" aria-current="true"')
        self.assertContains(response, "Alpha / Head Office")
        self.assert_devices(self.office_pc)
        for invalid in (f"{self.alpha.pk}/{self.branch.pk}", f"{self.alpha.pk}/", f"/{self.office.pk}"):
            self.assertEqual(self.change_scope(scope=invalid).status_code, 404)
            self.assert_devices(self.office_pc)

    def test_scope_actions_keep_compatible_detail_pages(self):
        detail_url = reverse("device-detail", args=[self.office_pc.pk])
        target = {"target": "device-detail", "target_pk": self.office_pc.pk, "destination": "devices"}
        self.assertRedirects(
            self.change_scope(scope=f"{self.alpha.pk}/{self.office.pk}", tab="asset", **target),
            f"{detail_url}?tab=asset",
        )
        self.assertRedirects(self.change_scope(scope=self.beta.pk, **target), reverse("devices"))
        self.assert_devices(self.beta_pc)
        self.assertRedirects(self.change_scope(scope="", **target), detail_url)

    def test_customer_views_do_not_switch_scope_and_counts_follow_scope(self):
        self.office_pc.last_seen = timezone.now()
        self.office_pc.patch_scan_at = self.office_pc.last_seen
        self.office_pc.available_updates = [{"title": "Test update"}]
        self.office_pc.save(update_fields=["last_seen", "patch_scan_at", "available_updates"])

        directory = self.client.get(reverse("customers"), {"q": "ALP"})
        (row,) = directory.context["customers"]
        self.assertEqual((row.site_total, row.device_total, row.device_online, row.device_offline, row.device_updates),
                         (1, 2, 1, 1, 1))
        url = reverse("customer-detail", args=[self.alpha.pk])
        page = self.client.get(url, {"tab": "sites"})
        (site,) = page.context["sites"]
        self.assertEqual((site.device_total, site.device_online, site.device_offline, site.device_updates), (1, 1, 0, 1))
        self.assertContains(page, "Open site scope")
        self.assertIsNone(page.context["shell_scope"].customer)
        self.assert_devices(self.office_pc, self.alpha_pc, self.beta_pc, self.unassigned)

        self.change_scope(scope=f"{self.alpha.pk}/{self.office.pk}")
        page = self.client.get(url, {"tab": "devices"})
        self.assertEqual(page.context["counts"]["device_total"], 1)
        self.assertEqual(list(page.context["devices"]), [self.office_pc])
        (row,) = self.client.get(reverse("customers")).context["customers"]
        self.assertEqual((row.site_total, row.device_total, row.device_offline), (1, 1, 0))

    def test_customer_and_site_edit_actions_validate_scope(self):
        url = reverse("customer-detail", args=[self.alpha.pk])
        self.assertRedirects(self.client.post(url, {"action": "edit-customer", "name": "Alpha Ltd"}),
                             f"{url}?tab=settings")
        self.alpha.refresh_from_db()
        self.assertEqual(self.alpha.name, "Alpha Ltd")
        self.assertRedirects(self.client.post(url, {"action": "site", "name": "Warehouse"}),
                             f"{url}?tab=sites")
        warehouse = self.alpha.sites.get(name="Warehouse")
        duplicate = self.client.post(url, {"action": "edit-site", "site": warehouse.pk, "name": self.office.name})
        self.assertContains(duplicate, "This customer already has a site with that name.")
        self.change_scope(scope=f"{self.alpha.pk}/{self.office.pk}")
        self.assertEqual(self.client.post(url, {"action": "edit-site", "site": warehouse.pk, "name": "Store"}).status_code, 404)
        self.assertRedirects(self.client.post(url, {"action": "edit-site", "site": self.office.pk, "name": "Main"}),
                             f"{url}?tab=sites")
        self.office.refresh_from_db()
        self.assertEqual(self.office.name, "Main")
