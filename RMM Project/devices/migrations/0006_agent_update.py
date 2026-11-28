import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0005_device_patch_discovery")]
    operations = [
        migrations.CreateModel(
            name="AgentUpdate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("version", models.CharField(max_length=14)),
                ("sha256", models.CharField(max_length=64)),
                ("status", models.CharField(default="queued", max_length=12)),
                ("error", models.CharField(blank=True, max_length=500)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("device", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="agent_updates", to="devices.device")),
            ],
        ),
    ]
