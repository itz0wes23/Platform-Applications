from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0004_device_inventory")]
    operations = [
        migrations.AddField(model_name="device", name="available_updates", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="device", name="patch_scan_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="device", name="patch_scan_error", field=models.CharField(blank=True, max_length=500)),
    ]
