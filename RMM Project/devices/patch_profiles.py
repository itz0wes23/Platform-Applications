"""Resolve patch configuration for both live delivery and proposed changes."""

from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from agent.windows.services.patch_recurrence import ADVANCED_SCHEMA

from .models import Device, DevicePatchConfiguration, PatchAssignment, PatchPolicy

MAX_VERSION = 2**31 - 1


class ConfigurationVersionExhausted(Exception):
    pass


@dataclass(frozen=True)
class AssignmentTarget:
    level: str
    pk: int | None = None
    device_class: str = ""

    @classmethod
    def from_assignment(cls, assignment):
        for level in ("device", "site", "customer"):
            pk = getattr(assignment, f"{level}_id")
            if pk is not None:
                return cls(level, pk, assignment.device_class)
        return cls("system", device_class=assignment.device_class)


@dataclass(frozen=True)
class EffectiveConfiguration:
    status: str
    source: AssignmentTarget | None = None
    profile_id: int | None = None
    configuration: dict = field(default_factory=dict)
    profile_name: str = field(default="", compare=False)

    @property
    def status_label(self):
        return {
            "direct": "Directly assigned",
            "inherited": "Inherited",
            "explicitly_disabled": "Explicitly disabled",
            "profile_disabled": "Profile disabled or archived",
            "excluded": "Outside profile applicability",
            "unassigned": "Unassigned",
        }[self.status]

    @property
    def managed(self):
        return self.status in ("direct", "inherited")

    @property
    def identity(self):
        source = self.source
        return [
            self.status, self.profile_id,
            [source.level, source.pk, source.device_class] if source else None,
        ]


class ProfileResolver:
    def __init__(self, devices):
        devices = list(devices)
        self.assignments = {
            AssignmentTarget.from_assignment(row): row.profile
            for row in PatchAssignment.objects.filter(
                Q(device_id__in={device.pk for device in devices})
                | Q(site_id__in={device.site_id for device in devices if device.site_id})
                | Q(customer_id__in={device.customer_id for device in devices if device.customer_id})
                | Q(device_id=None, site_id=None, customer_id=None)
            ).select_related("profile")
        }

    def resolve(self, device, *, assignments=None, profile_changes=None):
        assignments = self.assignments if assignments is None else assignments
        for target in self.targets(device):
            if target not in assignments:
                continue
            profile = assignments[target]
            if profile is None:
                return EffectiveConfiguration("explicitly_disabled", target)
            if profile_changes and profile.pk in profile_changes:
                profile = profile_changes[profile.pk]
            if not profile.enabled or profile.archived_at:
                status = "profile_disabled"
            elif (
                device.platform != Device.Platform.WINDOWS or device.platform not in profile.platforms
                or (profile.device_classes and device.patch_device_class not in profile.device_classes)
                or profile.configuration_schema not in (1, ADVANCED_SCHEMA)
                or (profile.configuration_schema == ADVANCED_SCHEMA and "windows" not in profile.configuration)
            ):
                status = "excluded"
            else:
                status = "direct" if target.level == "device" else "inherited"
            config = profile.configuration if status in ("direct", "inherited") else {}
            if "windows" in config and profile.configuration_schema == 1:
                config = {key: value for key, value in config.items() if key != "windows"}
            elif config and profile.configuration_schema == ADVANCED_SCHEMA:
                config = {
                    "schema": ADVANCED_SCHEMA, "profile_id": profile.pk, "profile_name": profile.name,
                    **{key: config[key] for key in ("timezone", "scope", "windows")},
                }
            return EffectiveConfiguration(
                status, target, profile.pk, config,
                profile.name,
            )
        return EffectiveConfiguration("unassigned")

    @staticmethod
    def targets(device):
        yield AssignmentTarget("device", device.pk)
        for level, pk in (("site", device.site_id), ("customer", device.customer_id), ("system", None)):
            if pk is not None or level == "system":
                if device.patch_device_class:
                    yield AssignmentTarget(level, pk, device.patch_device_class)
                yield AssignmentTarget(level, pk)

    def preview(self, devices, *, assignments=None, profiles=None):
        """Compare proposed assignments (including removals) or profile settings without writes."""
        proposed = self.assignments.copy()
        for target, change in (assignments or {}).items():
            if change is REMOVE_OVERRIDE:
                proposed.pop(target, None)
            else:
                proposed[target] = change
        for device in devices:
            before = self.resolve(device)
            after = self.resolve(device, assignments=proposed, profile_changes=profiles)
            relevant = [
                target for target in self.targets(device)
                if target in (assignments or {}) or (
                    self.assignments.get(target) is not None
                    and self.assignments[target].pk in (profiles or {})
                )
            ]
            yield AssignmentImpact(
                device.pk, before, after,
                bool(relevant and after.source and after.source not in relevant and before == after),
            )


REMOVE_OVERRIDE = object()


@dataclass(frozen=True)
class AssignmentImpact:
    device_id: int
    before: EffectiveConfiguration
    after: EffectiveConfiguration
    overridden: bool

    @property
    def changed(self):
        return self.before != self.after

    @property
    def unattended_changed(self):
        return enables_unattended(self.before.configuration, self.after.configuration)


def enables_unattended(before, after):
    if after.get("windows"):
        previous_windows = {
            window["id"]: {key: value for key, value in window.items() if key != "name"}
            for window in before.get("windows", [])
        }
        return any(
            window["enabled"] and window["kind"] != "scan" and (
                {key: value for key, value in window.items() if key != "name"} != previous_windows.get(window["id"])
                or before.get("timezone") != after.get("timezone")
                or (window["kind"] == "install" and before.get("scope") != after.get("scope"))
            ) for window in after["windows"]
        )
    previous = before.get("schedules", {})
    return any(
        after.get("schedules", {}).get(kind) and (
            after["schedules"][kind] != previous.get(kind)
            or after.get("timezone") != before.get("timezone")
            or (kind == "install" and after.get("scope") != before.get("scope"))
        )
        for kind in ("install", "patch_reboot", "scheduled_reboot")
    )


@transaction.atomic
def deliver_configuration(device_id, acknowledged, pending_reboot, scheduler_schema=1, applied=None, failure=None):
    # Lock the parent even on first contact, when no configuration row exists.
    device = Device.objects.select_for_update().get(pk=device_id)
    current = DevicePatchConfiguration.objects.filter(device=device).first()
    effective = ProfileResolver([device]).resolve(device)
    if current is None:
        legacy_version = PatchPolicy.objects.filter(pk=1).values_list("version", flat=True).first() or 0
        current = DevicePatchConfiguration(device=device, version=max(legacy_version, device.patch_policy_seen_version or 0))
    now = timezone.now()
    current.scheduler_schema = scheduler_schema
    if current.delivered_version is not None and acknowledged == current.delivered_version:
        current.acknowledged_version = acknowledged
        current.acknowledged_at = now
    if scheduler_schema == ADVANCED_SCHEMA:
        if applied is not None and applied == acknowledged == current.delivered_version:
            current.applied_version = applied
            current.applied_at = now
            current.apply_error = ""
        if failure and failure["version"] == current.delivered_version:
            current.apply_error = failure["message"]
    if effective.configuration.get("schema", 1) > scheduler_schema:
        # Unexpected downgrade or location/enrolment change. Keep the endpoint's last saved policy.
        current.save()
        return None
    if (
        current.identity != effective.identity or current.configuration != effective.configuration
        or acknowledged > current.version
    ):
        floor = max(current.version, acknowledged)
        if floor >= MAX_VERSION:
            raise ConfigurationVersionExhausted
        current.version = floor + 1
        current.identity = effective.identity
        current.configuration = effective.configuration
        current.apply_error = ""
    current.delivered_version = current.version
    current.delivered_at = now
    current.save()
    device.patch_policy_seen_version = acknowledged
    device.patch_policy_seen_at = now
    device.patch_policy_pending_reboot = pending_reboot
    device.save(update_fields=["patch_policy_seen_version", "patch_policy_seen_at", "patch_policy_pending_reboot"])
    return {"version": current.version, "configuration": current.configuration}

