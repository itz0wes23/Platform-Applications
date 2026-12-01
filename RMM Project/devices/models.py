from django.conf import settings
from django.db import models


class PatchDeviceClass(models.TextChoices):
    SERVER = "server", "Server"
    WORKSTATION = "workstation", "Workstation"
    LAPTOP = "laptop", "Laptop"


class Customer(models.Model):
    name = models.CharField(max_length=120, unique=True)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name


class Site(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="sites")
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [models.UniqueConstraint(fields=["customer", "name"], name="unique_customer_site_name")]

    def __str__(self):
        return self.name


class Device(models.Model):
    class Platform(models.TextChoices):
        WINDOWS = "windows", "Windows"
        UBUNTU = "ubuntu", "Ubuntu"
        DEBIAN = "debian", "Debian"
        MACOS = "macos", "macOS"

    hostname = models.CharField(max_length=255)
    patch_device_class = models.CharField(max_length=12, choices=PatchDeviceClass.choices, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True, related_name="devices")
    site = models.ForeignKey(Site, on_delete=models.PROTECT, null=True, blank=True, related_name="devices")
    platform = models.CharField(max_length=12, choices=Platform.choices)
    os_version = models.CharField(max_length=100, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    updater_version = models.CharField(max_length=14, blank=True)
    last_transport = models.CharField(max_length=5, blank=True)
    inventory = models.JSONField(default=dict, blank=True)
    installed_updates = models.JSONField(default=list, blank=True)
    reboot_status = models.JSONField(default=dict, blank=True)
    available_updates = models.JSONField(default=list, blank=True)
    patch_installer_seen_at = models.DateTimeField(null=True, blank=True)
    patch_dispatcher_seen_at = models.DateTimeField(null=True, blank=True)
    patch_scan_at = models.DateTimeField(null=True, blank=True)
    patch_scan_error = models.CharField(max_length=500, blank=True)
    inventory_at = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    uptime_seconds = models.PositiveBigIntegerField(null=True, blank=True)
    patch_policy_seen_version = models.PositiveIntegerField(null=True)
    patch_policy_seen_at = models.DateTimeField(null=True)
    patch_policy_pending_reboot = models.BooleanField(null=True)

    @property
    def uptime_display(self):
        if self.uptime_seconds is None:
            return "Unavailable"
        days, minutes = divmod(self.uptime_seconds // 60, 24 * 60)
        hours, minutes = divmod(minutes, 60)
        return f"{days} Days, {hours} Hours, {minutes} Minutes"

    class Meta:
        ordering = ["hostname", "pk"]


class EnrollmentToken(models.Model):
    digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, null=True)
    site = models.ForeignKey(Site, on_delete=models.CASCADE, null=True)


class AgentCredential(models.Model):
    digest = models.CharField(max_length=64, unique=True)
    heartbeat_digest = models.CharField(max_length=64, unique=True, null=True)
    device = models.OneToOneField(Device, on_delete=models.CASCADE)


class AgentUpdate(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="agent_updates")
    version = models.CharField(max_length=14)
    sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=12, default="queued")
    error = models.CharField(max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class PatchScanJob(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="patch_scan_jobs")
    status = models.CharField(max_length=12, default="queued")
    queued_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    baseline_scan_id = models.UUIDField(blank=True, null=True)
    error = models.CharField(max_length=500, blank=True)


class PatchInstallJob(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="patch_install_jobs")
    status = models.CharField(max_length=12, default="queued")
    selections = models.JSONField(default=list)
    results = models.JSONField(default=list, blank=True)
    reboot_required = models.BooleanField(blank=True, null=True)
    queued_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    error = models.CharField(max_length=500, blank=True)


class RebootJob(models.Model):
    class Mode(models.TextChoices):
        FORCE = "force", "Force"
        POLITE_FORCED = "polite-forced", "Polite Forced"
        POLITE = "polite", "Polite"

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="reboot_jobs")
    mode = models.CharField(max_length=16, choices=Mode.choices)
    status = models.CharField(max_length=20, default="queued")
    queued_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)


class PatchPolicy(models.Model):
    version = models.PositiveIntegerField(default=0)
    configuration = models.JSONField(default=dict)
    devices = models.ManyToManyField(Device, related_name="patch_policies")


class ScheduledPatchRun(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE)
    run_id = models.CharField(max_length=80)
    started_at = models.DateTimeField(null=True)
    scheduled_for = models.DateTimeField(null=True)
    configuration_version = models.PositiveIntegerField(null=True)
    profile_snapshot_id = models.PositiveBigIntegerField(null=True)
    window_id = models.UUIDField(null=True)
    finished_at = models.DateTimeField()
    kind = models.CharField(max_length=16)
    status = models.CharField(max_length=24)
    result = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["device", "run_id"], name="unique_device_schedule_run")]
        indexes = [models.Index(fields=["device", "-scheduled_for"], name="patch_run_device_slot")]


class PatchProfile(models.Model):
    name = models.CharField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    enabled = models.BooleanField(default=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    platforms = models.JSONField(default=list)
    device_classes = models.JSONField(default=list, blank=True)
    configuration = models.JSONField(default=dict, blank=True)
    configuration_schema = models.PositiveSmallIntegerField(default=1)
    legacy = models.BooleanField(default=False, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["legacy"], condition=models.Q(legacy=True), name="one_legacy_patch_profile"),
        ]

    def __str__(self):
        return self.name


class PatchAssignment(models.Model):
    device = models.OneToOneField(Device, null=True, blank=True, on_delete=models.CASCADE)
    site = models.ForeignKey(Site, null=True, blank=True, on_delete=models.CASCADE)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.CASCADE)
    device_class = models.CharField(max_length=12, choices=PatchDeviceClass.choices, blank=True)
    # A row without a profile explicitly disables scheduled patching.
    profile = models.ForeignKey(PatchProfile, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(device__isnull=True, site__isnull=True)
                    | models.Q(device__isnull=True, customer__isnull=True)
                    | models.Q(site__isnull=True, customer__isnull=True, device_class="")
                ),
                name="patch_assignment_one_target",
            ),
            models.CheckConstraint(
                condition=models.Q(device_class__in=["", *PatchDeviceClass.values]),
                name="patch_assignment_valid_class",
            ),
            models.UniqueConstraint(
                fields=["site", "device_class"], condition=models.Q(site__isnull=False),
                name="unique_site_patch_assignment",
            ),
            models.UniqueConstraint(
                fields=["customer", "device_class"], condition=models.Q(customer__isnull=False),
                name="unique_customer_patch_assignment",
            ),
            models.UniqueConstraint(
                fields=["device_class"], condition=models.Q(device__isnull=True, site__isnull=True, customer__isnull=True),
                name="unique_system_patch_assignment",
            ),
        ]


class DevicePatchConfiguration(models.Model):
    device = models.OneToOneField(Device, primary_key=True, on_delete=models.CASCADE)
    version = models.PositiveIntegerField(default=0)
    identity = models.JSONField(null=True)
    configuration = models.JSONField(default=dict)
    delivered_version = models.PositiveIntegerField(null=True)
    delivered_at = models.DateTimeField(null=True)
    acknowledged_version = models.PositiveIntegerField(null=True)
    acknowledged_at = models.DateTimeField(null=True)
    applied_version = models.PositiveIntegerField(null=True)
    applied_at = models.DateTimeField(null=True)
    scheduler_schema = models.PositiveSmallIntegerField(default=1)
    apply_error = models.CharField(max_length=400, blank=True)


class PatchAuditEvent(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    actor_name = models.CharField(max_length=150)
    action = models.CharField(max_length=40)
    scope = models.JSONField(default=dict)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
