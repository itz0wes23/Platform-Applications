import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0007_device_patch_details")]
    operations = [
        migrations.CreateModel(
            name="PatchScanJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(default="queued", max_length=12)),
                ("queued_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("baseline_scan_id", models.UUIDField(blank=True, null=True)),
                ("error", models.CharField(blank=True, max_length=500)),
                ("device", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="patch_scan_jobs", to="devices.device")),
            ],
        ),
    ]
