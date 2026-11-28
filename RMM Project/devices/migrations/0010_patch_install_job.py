import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0009_device_patch_dispatcher")]
    operations = [
        migrations.AddField(
            model_name="device", name="patch_installer_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="PatchInstallJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(default="queued", max_length=12)),
                ("selections", models.JSONField(default=list)),
                ("results", models.JSONField(blank=True, default=list)),
                ("reboot_required", models.BooleanField(blank=True, null=True)),
                ("queued_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("error", models.CharField(blank=True, max_length=500)),
                ("device", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="patch_install_jobs", to="devices.device")),
            ],
        ),
    ]
