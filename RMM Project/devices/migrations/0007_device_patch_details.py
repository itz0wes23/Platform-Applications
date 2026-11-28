from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0006_agent_update")]
    operations = [
        migrations.AddField(model_name="device", name="installed_updates", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="device", name="reboot_status", field=models.JSONField(blank=True, default=dict)),
    ]
