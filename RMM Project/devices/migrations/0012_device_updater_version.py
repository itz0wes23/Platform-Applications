from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0011_device_uptime")]
    operations = [
        migrations.AddField(
            model_name="device",
            name="updater_version",
            field=models.CharField(blank=True, max_length=14),
        ),
    ]
