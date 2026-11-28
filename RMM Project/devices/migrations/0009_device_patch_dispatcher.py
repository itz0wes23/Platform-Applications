from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0008_patch_scan_job")]
    operations = [
        migrations.AddField(
            model_name="device", name="patch_dispatcher_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
