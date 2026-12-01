import json
from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from agent.windows.updater.release_signature import version_parts

from .enrollment import agent_transport, authenticated_windows_device
from .models import Device, RebootJob
from .scope import scoped_devices, staff_required

QUEUE_TIMEOUT = timedelta(minutes=5)
RUN_TIMEOUT = timedelta(hours=2, minutes=5)


def supports_reboots(device):
    try:
        return device.platform == Device.Platform.WINDOWS and version_parts(device.agent_version) >= (0, 2, 30)
    except ValueError:
        return False


def expire_reboots(device):
    now = timezone.now()
    device.reboot_jobs.filter(status="queued", queued_at__lte=now - QUEUE_TIMEOUT).update(
        status="expired", finished_at=now,
    )
    device.reboot_jobs.filter(status="running", started_at__lte=now - RUN_TIMEOUT).update(
        status="expired", finished_at=now,
    )


@staff_required
@require_POST
def queue_reboot(request, pk):
    if not agent_transport(request):
        return JsonResponse({"error": "Use the HTTPS dashboard or the configured LAN address."}, status=403)
    mode = request.POST.get("mode")
    if mode not in RebootJob.Mode.values:
        return JsonResponse({"error": "Select a restart mode."}, status=400)
    device = get_object_or_404(scoped_devices(request), pk=pk)
    if not supports_reboots(device):
        return JsonResponse({"error": "Update the Windows agent to v0.2.30 or later."}, status=409)
    if request.POST.get("confirm") != "yes":
        return render(request, "devices/confirm_reboot.html", {"device": device, "mode": RebootJob.Mode(mode)})
    with transaction.atomic():
        device = get_object_or_404(scoped_devices(request, Device.objects.select_for_update()), pk=pk)
        expire_reboots(device)
        if device.reboot_jobs.filter(status__in=("queued", "running")).exists():
            return JsonResponse({"error": "A restart request is already active."}, status=409)
        device.reboot_jobs.create(mode=mode)
    messages.success(request, f"{RebootJob.Mode(mode).label} restart request queued for {device.hostname}.")
    return redirect("device-detail", pk=pk)


@csrf_exempt
@require_POST
@never_cache
def claim_reboot(request):
    device = authenticated_windows_device(request)
    if device is None:
        return JsonResponse({"error": "An enabled transport and a device credential are required."}, status=403)
    with transaction.atomic():
        device = Device.objects.select_for_update().get(pk=device.pk)
        expire_reboots(device)
        job = device.reboot_jobs.filter(status="queued").order_by("pk").first()
        if job is None:
            return JsonResponse({"job": None})
        job.started_at = timezone.now()
        job.status = "running"
        job.save(update_fields=["started_at", "status"])
    return JsonResponse({"job": job.pk, "mode": job.mode})


@csrf_exempt
@require_POST
def report_reboot(request, pk):
    device = authenticated_windows_device(request)
    if device is None:
        return JsonResponse({"error": "An enabled transport and a device credential are required."}, status=403)
    try:
        payload = json.loads(request.read(1024))
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid restart result."}, status=400)
    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in ("restart_requested", "declined", "failed", "busy", "no_session", "no_response"):
        return JsonResponse({"error": "Invalid restart result."}, status=400)
    allowed = ("running", "restart_requested") if status == "failed" else ("running",)
    device.reboot_jobs.filter(pk=pk, status__in=allowed).update(status=status, finished_at=timezone.now())
    return JsonResponse({"status": "ok"})
