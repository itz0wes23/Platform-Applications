from django.db import models


class Device(models.Model):
    class Platform(models.TextChoices):
        WINDOWS = "windows", "Windows"
        UBUNTU = "ubuntu", "Ubuntu"
        DEBIAN = "debian", "Debian"
        MACOS = "macos", "macOS"

    hostname = models.CharField(max_length=255)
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
