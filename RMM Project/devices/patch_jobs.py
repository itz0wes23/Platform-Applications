import json
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from agent.windows.updater.release_signature import version_parts

from .models import Device, PatchScanJob
from .scope import scoped_devices, staff_required

SCAN_TIMEOUT = timedelta(minutes=15)
DISPATCHER_TIMEOUT = timedelta(minutes=3)


def supports_scan_jobs(device):
    try:
        return device.platform == Device.Platform.WINDOWS and version_parts(device.agent_version) >= (0, 2, 19)
    except ValueError:
        return False


def dispatcher_ready(device):
    return bool(
        device.patch_dispatcher_seen_at
        and device.patch_dispatcher_seen_at > timezone.now() - DISPATCHER_TIMEOUT
    )


def expire_scan_jobs(device_id):
    PatchScanJob.objects.filter(
        device_id=device_id, status="running", started_at__lte=timezone.now() - SCAN_TIMEOUT
    ).update(status="failed", error="The device did not return a scan result within 15 minutes.", finished_at=timezone.now())


def next_scan_job(device_id):
    expire_scan_jobs(device_id)
    return PatchScanJob.objects.filter(device_id=device_id, status="queued").values_list("pk", flat=True).first()


@staff_required
@require_POST
def queue_patch_scan(request, pk):
    with transaction.atomic():
        device = get_object_or_404(scoped_devices(request, Device.objects.select_for_update()), pk=pk)
        result, blocked = request_scan(device)
        if blocked:
            return JsonResponse({"error": result}, status=409)
    return redirect(reverse("device-detail", args=[pk]) + "?tab=patches")


def request_scan(device):
    if not supports_scan_jobs(device):
        return "Update the Windows agent to v0.2.19 to request a scan.", True
    if not dispatcher_ready(device):
        return "The Windows scan dispatcher has not checked in recently.", True
    expire_scan_jobs(device.pk)
    if device.patch_scan_jobs.filter(status__in=("queued", "running")).exists():
        return "A scan is already queued or running.", False
    PatchScanJob.objects.create(device=device)
    return "Scan queued.", False


@staff_required
@require_POST
def queue_bulk_patch_scan(request):
    selected = request.POST.getlist("device")
    if not selected or any(not pk.isascii() or not pk.isdecimal() or len(pk) > 19 for pk in selected):
        return render(request, "devices/bulk_scan.html", {"error": "Select one or more devices."}, status=400)
    device_ids = list(dict.fromkeys(int(pk) for pk in selected))
    results = []
    devices = scoped_devices(request, Device.objects.select_for_update())
    for pk in device_ids:
        with transaction.atomic():
            device = devices.filter(pk=pk).first()
            if device is None:
                results.append((f"Device {pk}", "Device is unavailable."))
            else:
                result, _ = request_scan(device)
                results.append((device.hostname, result))
    return render(request, "devices/bulk_scan.html", {"results": results})


@csrf_exempt
@require_POST
def poll_patch_scan(request):
    from .enrollment import agent_secret, agent_transport, digest

    if not agent_transport(request):
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    devices = Device.objects.filter(
        platform=Device.Platform.WINDOWS, agentcredential__digest=digest(agent_secret(request))
    )
    device_id = devices.values_list("pk", flat=True).first()
    if device_id is None:
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    try:
        payload = json.loads(request.read(2049))
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid dispatcher check-in"}, status=400)
    scan_only = {"dispatcher": "windows-service"}
    with_install = {"dispatcher": "windows-service", "patch_install": True}
    if payload not in (scan_only, with_install):
        return JsonResponse({"patch_scan_job": None})
    now = timezone.now()
    fields = {"patch_dispatcher_seen_at": now}
    if payload == with_install:
        fields["patch_installer_seen_at"] = now
    if not devices.filter(pk=device_id).update(**fields):
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    scan_job = next_scan_job(device_id)
    offer = {"patch_scan_job": scan_job}
    if payload == with_install:
        from .patch_install import install_offer

        device = devices.filter(pk=device_id).first()
        if device is None:
            return JsonResponse({"error": "Invalid device credential"}, status=401)
        offer["patch_install_job"] = install_offer(device)
    return JsonResponse(offer)


@csrf_exempt
@require_POST
def patch_job_status(request, pk):
    from .enrollment import agent_secret, agent_transport, digest

    if not agent_transport(request):
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    try:
        payload = json.loads(request.read(2049))
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid scan job status"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid scan job status"}, status=400)
    jobs = PatchScanJob.objects.filter(device__agentcredential__digest=digest(agent_secret(request)))
    with transaction.atomic():
        job = get_object_or_404(jobs.select_for_update(of=("self",)), pk=pk)
        if payload.get("status") == "running" and job.status == "queued":
            baseline = payload.get("baseline")
            if baseline is not None:
                try:
                    baseline = UUID(baseline)
                except (TypeError, ValueError, AttributeError):
                    return JsonResponse({"error": "Invalid scan baseline"}, status=400)
            job.baseline_scan_id = baseline
            job.started_at = timezone.now()
            job.status = "running"
            job.save(update_fields=["status", "started_at", "baseline_scan_id"])
            return JsonResponse({"status": job.status, "claimed": True})
        if payload.get("status") == "failed" and job.status == "running":
            error = payload.get("error")
            if not isinstance(error, str) or not error or len(error) > 500 or "\x00" in error:
                return JsonResponse({"error": "Invalid scan error"}, status=400)
            job.status = "failed"
            job.error = error
            job.finished_at = timezone.now()
            job.save(update_fields=["status", "error", "finished_at"])
        return JsonResponse({"status": job.status, "claimed": False})


def finish_scan_job(device_id, scan_id, error):
    if scan_id is None:
        return
    PatchScanJob.objects.filter(device_id=device_id, status="running").exclude(
        baseline_scan_id=scan_id
    ).update(status="failed" if error else "succeeded", error=error, finished_at=timezone.now())
