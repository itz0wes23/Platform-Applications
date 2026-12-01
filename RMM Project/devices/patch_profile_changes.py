"""Scoped write operations for the profile editor and assignment workflows."""

import json
from copy import copy
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_time

from agent.windows.services.patch_recurrence import ADVANCED_SCHEMA, validate_advanced

from .models import Device, DevicePatchConfiguration, PatchAssignment, PatchAuditEvent, PatchDeviceClass, PatchPolicy, PatchProfile, Site
from .patch_profiles import REMOVE_OVERRIDE, AssignmentImpact, ProfileResolver, enables_unattended
from .scope import current_scope, is_platform_staff, scoped_devices

SCHEDULE_KINDS = ("scan", "install", "patch_reboot", "scheduled_reboot")
PROFILE_FIELDS = (
    "name", "description", "enabled", "archived_at", "platforms", "device_classes", "configuration", "configuration_schema",
)


def audit_patch_change(actor, action, scope, before, after):
    PatchAuditEvent.objects.create(
        actor=actor, actor_name=actor.get_username(), action=action, scope=scope, before=before, after=after,
    )


def lock_patch_changes():
    PatchPolicy.objects.select_for_update().get_or_create(pk=1)


def check_system_scope(request):
    if not is_platform_staff(request.user) or current_scope(request).customer:
        raise PermissionDenied("Shared patch profiles can only be changed in All Customers.")


def validate_profile(profile):
    profile.full_clean()
    if profile.platforms != [Device.Platform.WINDOWS]:
        raise ValidationError("Patch profiles currently support Windows devices.")
    if not isinstance(profile.device_classes, list) or any(
        value not in PatchDeviceClass.values for value in profile.device_classes
    ):
        raise ValidationError("Select supported device classes.")
    config = profile.configuration
    if profile.configuration_schema == ADVANCED_SCHEMA:
        try:
            validate_advanced(config)
        except ValueError as error:
            raise ValidationError(str(error)) from error
        return
    if profile.configuration_schema != 1:
        raise ValidationError("Unsupported scheduling schema.")
    if config == {}:
        return
    try:
        if set(config) - {"timezone", "scope", "schedules", "windows"} or config["scope"] not in ("security", "software"):
            raise ValueError
        ZoneInfo(config["timezone"])
        for kind, schedule in config["schedules"].items():
            clock, days = schedule["time"], schedule["days"]
            if (
                kind not in SCHEDULE_KINDS or set(schedule) != {"time", "days"}
                or len(clock) != 5 or parse_time(clock) is None
                or not isinstance(days, list) or not days
                or any(type(day) is not int or day not in range(7) for day in days)
                or len(set(days)) != len(days)
            ):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ValidationError("Supply Windows-compatible schedules, a time zone, and an update scope.") from exc


def profile_snapshot(profile):
    data = {field: getattr(profile, field) for field in PROFILE_FIELDS}
    data["archived_at"] = profile.archived_at.isoformat() if profile.archived_at else None
    return {"id": profile.pk, **data}


def impact_review(impacts, before, after):
    impacts = list(impacts)
    changed = [impact for impact in impacts if impact.changed]
    token = sha256(json.dumps([
        before, after,
        [[i.device_id, i.before.identity, i.before.configuration, i.after.identity, i.after.configuration, i.overridden]
         for i in impacts if i.changed or i.overridden],
    ], sort_keys=True).encode()).hexdigest()
    return {
        "token": token, "changed": changed, "impacts": impacts,
        "unattended": any(i.unattended_changed for i in changed),
        "newly_managed": sum(not i.before.managed and i.after.managed for i in changed),
        "newly_unmanaged": sum(i.before.managed and not i.after.managed for i in changed),
        "changing_profiles": sum(i.before.managed and i.after.managed and i.before.profile_id != i.after.profile_id for i in changed),
        "overridden": sum(i.overridden for i in impacts),
    }


def require_review(review, token, confirm):
    if review.get("upgrade_required"):
        raise ValidationError("Upgrade affected agents or assign them a compatible profile before applying these changes.")
    if review["token"] != token:
        raise ValidationError("The patch configuration changed. Preview the changes again.")
    if review["unattended"] and not confirm:
        raise ValidationError("Confirm changes to unattended installations or reboots.")


def check_review_capabilities(review, devices):
    advanced = {
        item.device_id for item in review["changed"]
        if item.after.configuration.get("schema") == ADVANCED_SCHEMA
    }
    capable = set(DevicePatchConfiguration.objects.filter(
        device_id__in=advanced, scheduler_schema=ADVANCED_SCHEMA,
    ).values_list("device_id", flat=True)) if advanced else set()
    review["upgrade_required"] = [device for device in devices if device.pk in advanced - capable]


def validate_device_patch_location(device, customer, site):
    proposed = copy(device)
    proposed.customer, proposed.site = customer, site
    effective = ProfileResolver([proposed]).resolve(proposed)
    if effective.configuration.get("schema") == ADVANCED_SCHEMA and not DevicePatchConfiguration.objects.filter(
        device=device, scheduler_schema=ADVANCED_SCHEMA,
    ).exists():
        raise ValidationError("Upgrade this agent or configure a compatible assignment before moving the device.")


def ensure_profile_fields(fields):
    if not fields.keys() <= set(PROFILE_FIELDS):
        raise ValidationError("Unexpected profile fields.")


@transaction.atomic
def create_profile(request, **fields):
    check_system_scope(request)
    ensure_profile_fields(fields)
    lock_patch_changes()
    profile = PatchProfile(**fields)
    validate_profile(profile)
    profile.save()
    audit_patch_change(request.user, "profile_created", {"level": "system"}, {}, profile_snapshot(profile))
    return profile


@transaction.atomic
def change_profile(request, profile_id, fields, *, token=None, confirm=False):
    check_system_scope(request)
    ensure_profile_fields(fields)
    if token is not None:
        lock_patch_changes()
    profile = get_object_or_404(PatchProfile, pk=profile_id)
    proposed = copy(profile)
    for field, value in fields.items():
        setattr(proposed, field, value)
    validate_profile(proposed)
    devices = Device.objects.order_by("pk")
    if token is not None:
        devices = devices.select_for_update()
    devices = list(scoped_devices(request, devices))
    before, after = profile_snapshot(profile), profile_snapshot(proposed)
    review = impact_review(ProfileResolver(devices).preview(devices, profiles={profile.pk: proposed}), before, after)
    check_review_capabilities(review, devices)
    if proposed.enabled and not proposed.archived_at and PatchAssignment.objects.filter(profile=profile).exists():
        previous = profile.configuration if profile.enabled and not profile.archived_at else {}
        review["unattended"] |= enables_unattended(previous, proposed.configuration)
    if token is None:
        return review
    require_review(review, token, confirm)
    if before != after:
        proposed.save()
        audit_patch_change(request.user, "profile_updated", {"level": "system"}, before, after)
    return review


@transaction.atomic
def delete_profile(request, profile_id):
    check_system_scope(request)
    lock_patch_changes()
    profile = get_object_or_404(PatchProfile, pk=profile_id)
    before = profile_snapshot(profile)
    profile.delete()  # The protected FK covers assignments to disabled or archived profiles as well.
    audit_patch_change(request.user, "profile_deleted", {"level": "system"}, before, {})


def assignment_devices(request, target):
    if not is_platform_staff(request.user):
        raise PermissionDenied
    scope = current_scope(request)
    devices = scoped_devices(request)
    if target.device_class not in ("", *PatchDeviceClass.values):
        raise ValidationError("Select a supported device class.")
    if target.level == "device" and not target.device_class:
        get_object_or_404(devices, pk=target.pk)
        devices = devices.filter(pk=target.pk)
    elif target.level == "site":
        sites = Site.objects.all()
        if scope.customer:
            sites = sites.filter(customer=scope.customer)
        if scope.site:
            sites = sites.filter(pk=scope.site.pk)
        get_object_or_404(sites, pk=target.pk)
        devices = devices.filter(site_id=target.pk)
    elif target.level == "customer":
        if scope.site:
            raise PermissionDenied("Switch to customer scope to change customer-wide assignments.")
        get_object_or_404(scope.customers(request), pk=target.pk)
        devices = devices.filter(customer_id=target.pk)
    elif target.level == "system" and target.pk is None:
        check_system_scope(request)
    else:
        raise ValidationError("Invalid assignment target.")
    return devices.filter(patch_device_class=target.device_class) if target.device_class else devices


@transaction.atomic
def change_assignment(request, target, decision, *, token=None, confirm=False):
    """Preview or apply a profile ID, None (disable), or REMOVE_OVERRIDE (inherit)."""
    if token is not None:
        if not is_platform_staff(request.user):
            raise PermissionDenied
        lock_patch_changes()
    devices = assignment_devices(request, target).order_by("pk")
    fields = {"device_class": target.device_class}
    if target.level == "system":
        fields.update(device_id=None, site_id=None, customer_id=None)
    else:
        fields[f"{target.level}_id"] = target.pk
    devices = list(devices.select_for_update() if token is not None else devices)
    if target.level == "device" and not devices:
        raise Http404("Device is outside the current scope.")
    old = PatchAssignment.objects.filter(**fields).first()
    profile = decision if decision in (REMOVE_OVERRIDE, None) else get_object_or_404(PatchProfile, pk=decision)
    scope = {"level": target.level, "id": target.pk, "device_class": target.device_class}
    before = {"decision": "inherit"} if old is None else {"profile_id": old.profile_id}
    after = {"decision": "inherit"} if profile is REMOVE_OVERRIDE else {"profile_id": profile.pk if profile else None}
    assignment_profile = profile if isinstance(profile, PatchProfile) else None
    review = impact_review(
        ProfileResolver(devices).preview(devices, assignments={target: profile}),
        before, [scope, after, profile_snapshot(assignment_profile) if assignment_profile else None],
    )
    check_review_capabilities(review, devices)
    if before != after and assignment_profile and assignment_profile.enabled and not assignment_profile.archived_at:
        review["unattended"] |= enables_unattended({}, assignment_profile.configuration)
    if token is None:
        return review
    require_review(review, token, confirm)
    if before != after:
        if profile is REMOVE_OVERRIDE:
            old.delete()
        elif old is None:
            PatchAssignment.objects.create(**fields, profile=profile)
        else:
            old.profile = profile
            old.save(update_fields=["profile"])
        audit_patch_change(request.user, "assignment_changed", scope, before, after)
    return review


@transaction.atomic
def change_device_class(request, device_id, device_class, *, token=None, confirm=False):
    if not is_platform_staff(request.user):
        raise PermissionDenied
    if device_class not in ("", *PatchDeviceClass.values):
        raise ValidationError("Select a supported device class.")
    devices = scoped_devices(request).filter(platform=Device.Platform.WINDOWS)
    if token is not None:
        lock_patch_changes()
        devices = devices.select_for_update()
    device = get_object_or_404(devices, pk=device_id)
    proposed = copy(device)
    proposed.patch_device_class = device_class
    resolver = ProfileResolver([device])
    impact = AssignmentImpact(device.pk, resolver.resolve(device), resolver.resolve(proposed), False)
    scope = {"level": "device", "id": device.pk}
    before = {"device_class": device.patch_device_class}
    after = {"device_class": device_class}
    review = impact_review([impact], [scope, before], after)
    check_review_capabilities(review, [device])
    if token is not None:
        require_review(review, token, confirm)
        if before != after:
            proposed.save(update_fields=["patch_device_class"])
            audit_patch_change(request.user, "device_class_changed", scope, before, after)
    return review
