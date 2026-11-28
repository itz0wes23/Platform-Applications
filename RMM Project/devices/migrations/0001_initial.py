from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Device",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("hostname", models.CharField(max_length=255)),
                ("platform", models.CharField(
                    choices=[("windows", "Windows"), ("ubuntu", "Ubuntu"), ("debian", "Debian"), ("macos", "macOS")],
                    max_length=12,
                )),
                ("os_version", models.CharField(blank=True, max_length=100)),
                ("last_seen", models.DateTimeField(blank=True, null=True)),
            ],
            options={"ordering": ["hostname", "pk"]},
        ),
    ]
