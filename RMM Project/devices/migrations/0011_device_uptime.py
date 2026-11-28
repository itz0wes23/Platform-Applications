from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0010_patch_install_job")]
    operations = [
        migrations.AddField(
            model_name="device",
            name="uptime_seconds",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
    ]
