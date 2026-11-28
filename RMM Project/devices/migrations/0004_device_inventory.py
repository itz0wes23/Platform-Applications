from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0003_http_heartbeat")]
    operations = [
        migrations.AddField(model_name="device", name="inventory", field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name="device", name="inventory_at", field=models.DateTimeField(blank=True, null=True)),
    ]
