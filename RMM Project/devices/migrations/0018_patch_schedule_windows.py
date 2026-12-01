from uuid import NAMESPACE_URL, uuid5

from django.db import migrations, models


LABELS = {"scan": "Detection", "install": "Installation", "patch_reboot": "Patch reboot",
          "scheduled_reboot": "Independent reboot"}


def add_windows(apps, schema_editor):
    profiles = apps.get_model("devices", "PatchProfile").objects.using(schema_editor.connection.alias)
    for profile in profiles.iterator():
        config = profile.configuration
        if not config or "windows" in config:
            continue
        config["windows"] = [
            {
                "id": str(uuid5(NAMESPACE_URL, f"homelab-rmm:profile:{profile.pk}:{kind}")),
                "name": LABELS[kind], "kind": kind, "enabled": True, "time": slot["time"],
                "duration_minutes": 15, "catch_up_minutes": 0,
                "recurrence": {"type": "weekly", "days": slot["days"]},
            }
            for kind, slot in config.get("schedules", {}).items()
        ]
        profiles.filter(pk=profile.pk).update(configuration=config)


def remove_windows(apps, schema_editor):
    profiles = apps.get_model("devices", "PatchProfile").objects.using(schema_editor.connection.alias)
    if profiles.filter(configuration_schema=2).exists():
        raise RuntimeError("Return advanced profiles and their agents to legacy configuration before reversing 0018.")
    for profile in profiles.iterator():
        if "windows" in profile.configuration:
            profile.configuration.pop("windows")
            profiles.filter(pk=profile.pk).update(configuration=profile.configuration)
    runs = apps.get_model("devices", "ScheduledPatchRun").objects.using(schema_editor.connection.alias)
    runs.filter(started_at__isnull=True).update(started_at=models.F("finished_at"))


class Migration(migrations.Migration):
    dependencies = [("devices", "0017_migrate_legacy_patch_policy")]
    operations = [
        migrations.AddField(
            model_name="devicepatchconfiguration", name="scheduler_schema", field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="devicepatchconfiguration", name="apply_error", field=models.CharField(blank=True, max_length=400),
        ),
        migrations.AddField(model_name="scheduledpatchrun", name="scheduled_for", field=models.DateTimeField(null=True)),
        migrations.AddField(model_name="scheduledpatchrun", name="configuration_version", field=models.PositiveIntegerField(null=True)),
        migrations.AddField(model_name="scheduledpatchrun", name="profile_snapshot_id", field=models.PositiveBigIntegerField(null=True)),
        migrations.AddField(model_name="scheduledpatchrun", name="window_id", field=models.UUIDField(null=True)),
        migrations.AlterField(model_name="scheduledpatchrun", name="started_at", field=models.DateTimeField(null=True)),
        migrations.AddIndex(
            model_name="scheduledpatchrun",
            index=models.Index(fields=["device", "-scheduled_for"], name="patch_run_device_slot"),
        ),
        migrations.RunPython(add_windows, remove_windows),
    ]
