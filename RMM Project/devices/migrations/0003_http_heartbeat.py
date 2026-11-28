from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("devices", "0002_agent_enrollment")]
    operations = [
        migrations.AddField(
            model_name="agentcredential",
            name="heartbeat_digest",
            field=models.CharField(max_length=64, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="device",
            name="last_transport",
            field=models.CharField(blank=True, max_length=5),
        ),
    ]
