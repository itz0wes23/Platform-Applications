import json
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .enrollment import agent_secret, agent_transport, digest
from .models import Device
from .patch_jobs import finish_scan_job

MAX_REPORT_BYTES = 2 * 1024 * 1024
REBOOT_FIELDS = {"windows_update_api", "component_servicing", "windows_update_registry"}
UPDATE_FIELDS = {"update_id", "revision", "title", "kb", "categories", "severity"}


def valid_text(value, limit):
    return isinstance(value, str) and len(value) <= limit and "\x00" not in value


def valid_update(update, *, installed=False):
    fields = UPDATE_FIELDS | {"installed_at"} if installed else UPDATE_FIELDS
    if not isinstance(update, dict) or set(update) != fields:
        return False
    if not valid_text(update["update_id"], 36):
        return False
    try:
        UUID(update["update_id"])
    except ValueError:
        return False
    if type(update["revision"]) is not int or not 0 <= update["revision"] <= 2147483647:
        return False
    if installed and update["installed_at"] is not None:
        if not valid_text(update["installed_at"], 64):
            return False
        try:
            when = parse_datetime(update["installed_at"])
        except ValueError:
            return False
        if when is None or timezone.is_naive(when):
            return False
    return (
        valid_text(update["title"], 1000) and bool(update["title"].strip())
        and valid_text(update["severity"], 100)
        and all(
            isinstance(update[key], list)
            and len(update[key]) <= 100
            and all(valid_text(item, 300) for item in update[key])
            for key in ("kb", "categories")
        )
    )


@csrf_exempt
@require_POST
@never_cache
def upload_patch_scan(request):
    if not agent_transport(request):
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    devices = Device.objects.filter(
        platform=Device.Platform.WINDOWS, agentcredential__digest=digest(agent_secret(request))
    )
    if not devices.exists():
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    body = request.read(MAX_REPORT_BYTES + 1)
    if len(body) > MAX_REPORT_BYTES:
        return JsonResponse({"error": "Patch scan report exceeds size limit"}, status=413)
    try:
        report = json.loads(body)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid patch scan report"}, status=400)
    if not isinstance(report, dict):
        return JsonResponse({"error": "Invalid patch scan report"}, status=400)
    scan_id = report.pop("scan_id", None)
    if scan_id is not None:
        try:
            scan_id = UUID(scan_id)
        except (TypeError, ValueError, AttributeError):
            return JsonResponse({"error": "Invalid patch scan ID"}, status=400)
    now = timezone.now()
    scanned_at = now
    if "scanned_at" in report:
        timestamp = report.pop("scanned_at")
        try:
            scanned_at = parse_datetime(timestamp) if valid_text(timestamp, 64) else None
        except ValueError:
            scanned_at = None
        if scanned_at is None or timezone.is_naive(scanned_at) or scanned_at > now + timedelta(minutes=5):
            return JsonResponse({"error": "Invalid patch scan time"}, status=400)
    if set(report) == {"error"} and valid_text(report["error"], 500) and report["error"].strip():
        fields = {"patch_scan_error": report["error"]}
    elif set(report) in ({"updates"}, {"updates", "installed", "reboot"}):
        updates = report["updates"]
        if not isinstance(updates, list) or not all(map(valid_update, updates)):
            return JsonResponse({"error": "Invalid available updates"}, status=400)
        fields = {
            "available_updates": updates, "patch_scan_at": scanned_at, "patch_scan_error": "",
            "installed_updates": [], "reboot_status": {},
        }
        if "installed" in report:
            installed, reboot = report["installed"], report["reboot"]
            if (
                not isinstance(installed, list) or not all(valid_update(update, installed=True) for update in installed)
                or not isinstance(reboot, dict) or set(reboot) != REBOOT_FIELDS
                or any(value is not None and type(value) is not bool for value in reboot.values())
            ):
                return JsonResponse({"error": "Invalid installed updates or reboot status"}, status=400)
            fields.update(installed_updates=installed, reboot_status=reboot)
    else:
        return JsonResponse({"error": "Invalid patch scan report"}, status=400)
    with transaction.atomic():
        device = devices.select_for_update(of=("self",)).only("pk", "patch_scan_at").first()
        if device is None:
            return JsonResponse({"error": "Invalid device credential"}, status=401)
        # Retried task reports can arrive after a newer scheduled scan.
        if device.patch_scan_at and device.patch_scan_at > scanned_at:
            return JsonResponse({"status": "ok"})
        Device.objects.filter(pk=device.pk).update(**fields)
        finish_scan_job(device.pk, scan_id, report.get("error", ""))
    return JsonResponse({"status": "ok"})
