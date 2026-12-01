from itertools import islice

from django.db import migrations


def migrate_legacy_policy(apps, schema_editor):
    db = schema_editor.connection.alias
    Policy = apps.get_model("devices", "PatchPolicy")
    Profile = apps.get_model("devices", "PatchProfile")
    Assignment = apps.get_model("devices", "PatchAssignment")
    Configuration = apps.get_model("devices", "DevicePatchConfiguration")
    Device = apps.get_model("devices", "Device")

    policy = Policy.objects.using(db).filter(pk=1).first()
    if policy is None:
        return
    profile, created = Profile.objects.using(db).get_or_create(
        legacy=True, defaults={
            "name": "Legacy Windows Patch Policy", "platforms": ["windows"], "configuration": policy.configuration,
        },
    )
    if not created:
        return
    selected = policy.devices.using(db).order_by("pk").values_list("pk", flat=True).iterator()
    while batch := list(islice(selected, 1000)):
        Assignment.objects.using(db).bulk_create([
            Assignment(device_id=pk, profile_id=profile.pk) for pk in batch
        ])

    devices = Device.objects.using(db).filter(platform="windows").order_by("pk").values_list(
        "pk", "patch_policy_seen_version",
    ).iterator()
    while batch := list(islice(devices, 1000)):
        assigned = set(Assignment.objects.using(db).filter(
            profile_id=profile.pk, device_id__in=[pk for pk, _ in batch],
        ).values_list("device_id", flat=True))
        Configuration.objects.using(db).bulk_create([
            Configuration(
                device_id=pk,
                version=max(policy.version, acknowledged or 0),
                identity=(
                    None if (acknowledged or 0) > policy.version else
                    ["direct", profile.pk, ["device", pk, ""]] if pk in assigned else ["unassigned", None, None]
                ),
                configuration=policy.configuration if pk in assigned else {},
            )
            for pk, acknowledged in batch
        ])


class Migration(migrations.Migration):
    dependencies = [("devices", "0016_patch_profile_architecture")]
    # The original policy and membership are retained for operational rollback.
    operations = [migrations.RunPython(migrate_legacy_policy, migrations.RunPython.noop)]

