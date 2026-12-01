import json
from copy import copy
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_time
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from agent.windows.services.patch_recurrence import ADVANCED_SCHEMA

from .enrollment import authenticated_windows_device
from .models import Device, PatchAssignment, PatchProfile, ScheduledPatchRun
from .patch_discovery import REBOOT_FIELDS, valid_update
from .patch_profile_changes import audit_patch_change, impact_review, lock_patch_changes
from .patch_profiles import (
    MAX_VERSION, REMOVE_OVERRIDE, AssignmentTarget, ConfigurationVersionExhausted, ProfileResolver, deliver_configuration,
)
from .scope import current_scope, location_id, scoped_devices, staff_required

SCHEDULES = {"scan": "Scan", "install": "Install", "patch_reboot": "Patch reboot", "scheduled_reboot": "Scheduled reboot"}
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def schedule_rows(configuration, *, include_disabled=False):
    if "windows" in configuration and ("schedules" not in configuration or configuration.get("schema") == ADVANCED_SCHEMA):
        rows = []
        for window in configuration["windows"]:
            rule = window["recurrence"]
            recurrence = {
                "daily": "Daily", "weekly": ", ".join(DAYS[day] for day in rule.get("days", [])),
                "interval": f"Every {rule.get('hours')} hours", "month_day": f"Day {rule.get('day')} each month",
                "month_weekday": (
                    f"{ {1: 'First', 2: 'Second', 3: 'Third', 4: 'Fourth', -1: 'Last'}.get(rule.get('ordinal')) } "
                    f"{DAYS[rule.get('weekday', 0)]} each month"
                ),
            }[rule["type"]]
            rows.append((window["kind"], window["name"], {**window, "recurrence_label": recurrence}))
        return rows
    schedules = configuration.get("schedules", {})
    return [(kind, label, schedules.get(kind, {})) for kind, label in SCHEDULES.items() if include_disabled or kind in schedules]


@transaction.atomic
def legacy_profile_change(request, devices, selected, config):
    # Serialize writes via the legacy anchor, including the first edit of a fresh installation.
    if request.POST.get("preview"):
        lock_patch_changes()
        devices = list(scoped_devices(request, Device.objects.select_for_update()).filter(
            platform=Device.Platform.WINDOWS,
        ).order_by("pk"))
    profile = PatchProfile.objects.filter(legacy=True).first()
    if profile and profile.configuration_schema != 1:
        raise ValidationError("Use the patch profile editor for advanced schedules.")
    if profile and (not profile.enabled or profile.archived_at):
        raise ValidationError("The legacy patch profile is disabled or archived.")
    proposed = copy(profile) if profile else PatchProfile(
        name="Legacy Windows Patch Policy", platforms=[Device.Platform.WINDOWS], legacy=True,
    )
    proposed.configuration = config
    resolver = ProfileResolver(devices)
    targets = {device.pk: AssignmentTarget("device", device.pk) for device in devices}
    if not selected <= targets.keys():
        raise ValidationError("Selected devices have changed. Review the current selection.")
    direct = {pk for pk, target in targets.items() if profile and resolver.assignments.get(target) == profile}
    protected = {
        pk for pk, target in targets.items()
        if target in resolver.assignments and pk not in direct
    }
    if selected & protected:
        raise ValidationError("Selected devices include a patch assignment managed outside this form.")

    changes = {targets[pk]: proposed for pk in selected - direct}
    changes.update({targets[pk]: REMOVE_OVERRIDE for pk in direct - selected})
    changes.update({
        impact.before.source: None
        for impact in resolver.preview(devices, assignments=changes)
        if impact.device_id in direct - selected and impact.after.managed
    })
    old_config = profile.configuration if profile else {}
    before = {"profile_id": profile.pk if profile else None, "configuration": old_config, "devices": sorted(direct)}
    after = {
        "configuration": config, "devices": sorted(selected),
        "explicitly_disabled": sorted(target.pk for target, value in changes.items() if value is None),
    }
    review = impact_review(resolver.preview(
        devices, assignments=changes, profiles={profile.pk: proposed} if profile else None,
    ), before, after)
    if request.POST.get("preview") != review["token"] or (review["unattended"] and request.POST.get("confirm") != "yes"):
        if request.POST.get("preview"):
            transaction.set_rollback(True)
        return review
    if profile and old_config == config and not changes:
        return None
    proposed.save()
    for target, value in changes.items():
        if value is REMOVE_OVERRIDE:
            PatchAssignment.objects.filter(device_id=target.pk, profile=profile).delete()
        elif value is None:
            PatchAssignment.objects.filter(device_id=target.pk, profile=profile).update(profile=None)
        else:
            PatchAssignment.objects.create(device_id=target.pk, profile=proposed)
    after["profile_id"] = proposed.pk
    audit_patch_change(request.user, "legacy_profile_updated" if profile else "profile_created", {"level": "system"}, before, after)
    return None


@staff_required
@require_http_methods(["GET", "POST"])
def policy_page(request):
    read_only = current_scope(request).customer is not None
    if read_only and request.method == "POST":
        return HttpResponseForbidden("Switch to All Customers to edit the system schedule.")
    profile = PatchProfile.objects.filter(legacy=True).first()
    if profile and profile.configuration_schema == ADVANCED_SCHEMA:
        return redirect("patch-profile-edit", pk=profile.pk)
    devices = list(scoped_devices(request).filter(platform=Device.Platform.WINDOWS).select_related(
        "devicepatchconfiguration",
    ).order_by("pk"))
    resolver = ProfileResolver(devices)
    effective = {device.pk: resolver.resolve(device) for device in devices}
    config = profile.configuration if profile else {}
    selected = {
        pk for pk, result in effective.items()
        if profile and result.profile_id == profile.pk and result.source.level == "device"
    }
    error = ""
    preview = None
    if request.method == "POST":
        config = {"timezone": config.get("timezone", settings.TIME_ZONE), "scope": request.POST.get("scope"), "schedules": {}}
        try:
            selected = {location_id(pk) for pk in request.POST.getlist("device")}
            if not selected <= effective.keys():
                raise ValueError("Select enrolled Windows devices.")
            if config["scope"] not in ("security", "software"):
                raise ValueError("Select which updates to install.")
            for kind in SCHEDULES:
                raw = request.POST.get(kind, "")
                if not raw:
                    continue
                days = sorted({int(day) for day in request.POST.getlist(f"{kind}_day")})
                clock = parse_time(raw)
                if clock is None or len(raw) != 5 or not days or any(day not in range(7) for day in days):
                    raise ValueError("Each enabled schedule needs a valid time and at least one day.")
                config["schedules"][kind] = {"time": clock.strftime("%H:%M"), "days": days}
            preview = legacy_profile_change(request, devices, selected, config)
        except (ValueError, OverflowError, ValidationError) as exc:
            error = str(exc)
        else:
            if preview is None:
                return redirect("patch-policy")
    changed = {impact.device_id: impact for impact in preview["changed"]} if preview else {}
    return render(request, "devices/patch_policy.html", {
        "profile": profile, "devices": devices, "selected": selected, "error": error, "read_only": read_only,
        "preview": preview,
        "preview_rows": [
            (device, impact, schedule_rows(impact.before.configuration), schedule_rows(impact.after.configuration))
            for device in devices
            if (impact := changed.get(device.pk))
        ],
        "device_rows": [
            (device, effective[device.pk], effective[device.pk].source == AssignmentTarget("device", device.pk)
             and (profile is None or effective[device.pk].profile_id != profile.pk))
            for device in devices
        ],
        "schedules": schedule_rows(config, include_disabled=True),
        "days": list(enumerate(DAYS)), "scope": config.get("scope"), "time_zone": config.get("timezone", settings.TIME_ZONE),
    }, status=400 if error else 200)


@staff_required
def run_history(request, run=None):
    runs = ScheduledPatchRun.objects.filter(device__in=scoped_devices(request)).select_related("device")
    runs = runs.order_by(Coalesce("started_at", "scheduled_for", "finished_at").desc(), "-pk")
    if run is not None:
        return render(request, "devices/scheduled_run.html", {"run": get_object_or_404(runs, pk=run)})
    device = None
    if request.GET.get("device"):
        device = get_object_or_404(scoped_devices(request), pk=location_id(request.GET["device"]))
        runs = runs.filter(device=device)
    return render(request, "devices/run_history.html", {"runs": runs[:100], "history_device": device})


@csrf_exempt
@require_POST
@never_cache
def policy_for_agent(request):
    device = authenticated_windows_device(request)
    if device is None:
        return JsonResponse({"error": "Invalid device credential or transport."}, status=403)
    try:
        acknowledgement = json.loads(request.read(1024))
        installed = acknowledgement["version"]
        pending = acknowledgement["pending_patch_reboot"]
        schema = acknowledgement.get("scheduler_schema", 1)
        applied = acknowledgement.get("applied_version")
        failure = acknowledgement.get("apply_failure")
    except (ValueError, KeyError, TypeError, RecursionError):
        return JsonResponse({"error": "Invalid policy acknowledgement."}, status=400)
    if (
        type(installed) is not int or not 0 <= installed <= MAX_VERSION or type(pending) is not bool
        or type(schema) is not int or schema not in (1, ADVANCED_SCHEMA)
        or (applied is not None and (schema != ADVANCED_SCHEMA or type(applied) is not int or applied != installed))
        or (failure is not None and (
            schema != ADVANCED_SCHEMA or not isinstance(failure, dict)
            or type(failure.get("version")) is not int or not 0 <= failure["version"] <= MAX_VERSION
            or not isinstance(failure.get("message"), str) or not 1 <= len(failure["message"]) <= 400
            or "\x00" in failure["message"]
        ))
    ):
        return JsonResponse({"error": "Invalid policy acknowledgement."}, status=400)
    try:
        payload = deliver_configuration(device.pk, installed, pending, schema, applied, failure)
        if payload is None:
            return JsonResponse({"error": "Agent upgrade required. Keep the last successfully applied patch configuration."}, status=409)
        return JsonResponse(payload)
    except ConfigurationVersionExhausted:
        return JsonResponse({"error": "Patch configuration version limit reached."}, status=409)
    except Device.DoesNotExist:
        return JsonResponse({"error": "Device is no longer enrolled."}, status=403)


def valid_snapshot(snapshot):
    return (
        isinstance(snapshot, dict) and set(snapshot) == {"updates", "installed", "reboot"}
        and isinstance(snapshot["updates"], list) and all(map(valid_update, snapshot["updates"]))
        and isinstance(snapshot["installed"], list)
        and all(valid_update(row, installed=True) for row in snapshot["installed"])
        and isinstance(snapshot["reboot"], dict) and set(snapshot["reboot"]) == REBOOT_FIELDS
        and all(value is None or type(value) is bool for value in snapshot["reboot"].values())
    )


def run_time(value):
    time = parse_datetime(value)
    if time is None or timezone.is_naive(time):
        raise ValueError
    return time


def advanced_run_fields(report, started, finished):
    scheduled_for = run_time(report["scheduled_for"])
    version, profile_id = report["configuration_version"], report["profile_id"]
    if (
        scheduled_for > (started or finished) or type(version) is not int or not 0 <= version <= MAX_VERSION
        or type(profile_id) is not int or not 0 < profile_id <= 2**63 - 1
    ):
        raise ValueError
    result = report["result"]
    stages = result.get("stages", [])
    if not isinstance(stages, list) or len(stages) > 100:
        raise ValueError
    for stage in stages:
        if not isinstance(stage, dict) or stage["kind"] not in (
            "detection", "download", "installation", "reboot_requirement", "reboot_confirmation",
            "post_install_detection", "post_reboot_detection",
        ) or stage["status"] not in ("started", "succeeded", "failed", "skipped", "interrupted"):
            raise ValueError
        stage_start = run_time(stage["started_at"])
        stage_end = run_time(stage["finished_at"])
        if started is None or not started <= stage_start <= stage_end <= finished:
            raise ValueError
        stage["duration_seconds"] = round((stage_end - stage_start).total_seconds(), 3)
        stage["label"] = stage["kind"].replace("_", " ").capitalize()
    result["duration_seconds"] = round((finished - started).total_seconds(), 3) if started else None
    return {
        "scheduled_for": scheduled_for, "configuration_version": version,
        "profile_snapshot_id": profile_id, "window_id": UUID(report["window_id"]),
    }


@csrf_exempt
@require_POST
def report_scheduled_run(request):
    device = authenticated_windows_device(request)
    if device is None:
        return JsonResponse({"error": "Invalid device credential or transport."}, status=403)
    body = request.read(2 * 1024 * 1024 + 1)
    if len(body) > 2 * 1024 * 1024:
        return JsonResponse({"error": "Scheduled result exceeds size limit."}, status=413)
    try:
        report = json.loads(body)
        kind, status, result, run_id = (report[key] for key in ("kind", "status", "result", "run_id"))
        advanced = report.get("schema") == ADVANCED_SCHEMA
        started = run_time(report["started_at"]) if report["started_at"] is not None else None
        finished = run_time(report["finished_at"])
        allowed = ("succeeded", "skipped", "failed", "partial", "restarted")
        if (
            kind not in SCHEDULES or status not in (*allowed, *(("missed", "interrupted") if advanced else ()))
            or not isinstance(run_id, str) or not 1 <= len(run_id) <= 80 or not run_id.isascii() or "\x00" in run_id
            or (started is None and (not advanced or status not in ("missed", "skipped")))
            or not (started or finished) <= finished <= timezone.now() + timedelta(minutes=5) or not isinstance(result, dict)
        ):
            raise ValueError
        extra = advanced_run_fields(report, started, finished) if advanced else {}
        snapshot = result.get("snapshot")
        snapshot_at = run_time(result["snapshot_at"]) if advanced and snapshot is not None else finished
        if snapshot is not None and (
            (not advanced and (kind != "scan" or status != "succeeded")) or started is None
            or not started <= snapshot_at <= finished or not valid_snapshot(snapshot)
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        return JsonResponse({"error": "Invalid scheduled result."}, status=400)
    with transaction.atomic():
        _, created = ScheduledPatchRun.objects.get_or_create(device=device, run_id=run_id, defaults={
            "kind": kind, "status": status, "started_at": started, "finished_at": finished, "result": result, **extra,
        })
        if created and snapshot is not None:
            Device.objects.filter(Q(patch_scan_at__lt=snapshot_at) | Q(patch_scan_at__isnull=True), pk=device.pk).update(
                available_updates=snapshot["updates"], installed_updates=snapshot["installed"],
                reboot_status=snapshot["reboot"], patch_scan_at=snapshot_at, patch_scan_error="",
            )
    return JsonResponse({"status": "ok"})
