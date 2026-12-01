import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0012_device_updater_version")]
    operations = [
        migrations.CreateModel(
            name="RebootJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mode", models.CharField(choices=[("force", "Force"), ("polite-forced", "Polite Forced"), ("polite", "Polite")], max_length=16)),
                ("status", models.CharField(default="queued", max_length=20)),
                ("queued_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                ("device", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="reboot_jobs", to="devices.device")),
            ],
        ),
    ]
