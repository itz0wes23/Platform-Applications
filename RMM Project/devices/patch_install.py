import json
from datetime import timedelta
from uuid import UUID

from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from agent.windows.updater.release_signature import version_parts

from .models import Device, PatchInstallJob
from .patch_jobs import DISPATCHER_TIMEOUT

MAX_PATCHES = 20
INSTALL_TIMEOUT = timedelta(hours=2)
ACTIVE = ("queued", "running")


def patch_install_blocker(device):
    try:
        supported = device.platform == Device.Platform.WINDOWS and version_parts(device.agent_version) >= (0, 2, 20)
    except ValueError:
        supported = False
    if not supported:
        return "Update the Windows agent to v0.2.20 or later to install patches."

    now = timezone.now()
    if not device.patch_installer_seen_at or device.patch_installer_seen_at <= now - DISPATCHER_TIMEOUT:
        return "The patch installer has not checked in. Check the scan dispatcher and installation task on this device."
    if device.patch_scan_error or not device.patch_scan_at or device.patch_scan_at <= now - timedelta(hours=36):
        return "Run Scan now and wait for a successful scan before installing patches."
    if not device.available_updates:
        return "No available patches to select."
    return None


def selected_updates(device, keys):
    if not 1 <= len(keys) <= MAX_PATCHES or len(set(keys)) != len(keys):
        return None
    available = {f"{update['update_id']}:{update['revision']}": update for update in device.available_updates}
    if not all(key in available for key in keys):
        return None
    return [available[key] for key in keys]


def expire_installs(device):
    device.patch_install_jobs.filter(
        status="running", started_at__lte=timezone.now() - INSTALL_TIMEOUT
    ).update(status="failed", error="No installation result was received within two hours. Scan the device before retrying.", finished_at=timezone.now())


@staff_member_required(login_url="login")
@require_POST
def queue_patch_install(request, pk):
    with transaction.atomic():
        device = get_object_or_404(Device.objects.select_for_update(), pk=pk)
        expire_installs(device)
        blocker = patch_install_blocker(device)
        if blocker:
            return render(request, "devices/confirm_patch.html", {
                "device": device, "error": blocker,
            }, status=409)
        keys = request.POST.getlist("update")
        updates = selected_updates(device, keys)
        if updates is None:
            return render(request, "devices/confirm_patch.html", {
                "device": device, "error": f"Select between 1 and {MAX_PATCHES} updates from the current scan.",
            }, status=400)
        if device.patch_install_jobs.filter(status__in=ACTIVE).exists():
            return redirect(reverse("device-detail", args=[pk]) + "?tab=patches")
        if request.POST.get("confirm") != "yes":
            return render(request, "devices/confirm_patch.html", {
                "device": device, "updates": updates, "keys": keys,
            })
        PatchInstallJob.objects.create(device=device, selections=updates)
    return redirect(reverse("device-detail", args=[pk]) + "?tab=patches")


def install_offer(device):
    expire_installs(device)
    job = device.patch_install_jobs.filter(status__in=ACTIVE).order_by("pk").first()
    if job is None:
        return None
    return {
        "id": job.pk, "status": job.status,
        "updates": [{"update_id": u["update_id"], "revision": u["revision"]} for u in job.selections],
    }


def result_key(update):
    try:
        return str(UUID(update["update_id"])), update["revision"]
    except (ValueError, TypeError, AttributeError, KeyError):
        return None


def valid_results(results, selections):
    if not isinstance(results, list) or len(results) != len(selections):
        return False
    keys = set()
    for row in results:
        if not isinstance(row, dict) or set(row) != {"update_id", "revision", "status", "message", "hresult"}:
            return False
        key = result_key(row)
        if key is None or type(row["revision"]) is not int or key in keys:
            return False
        if row["status"] not in ("installed", "already_installed", "failed", "skipped"):
            return False
        if not isinstance(row["message"], str) or len(row["message"]) > 500 or "\x00" in row["message"]:
            return False
        if row["hresult"] is not None and (type(row["hresult"]) is not int or not -2147483648 <= row["hresult"] <= 4294967295):
            return False
        keys.add(key)
    return keys == {result_key(row) for row in selections}


@csrf_exempt
@require_POST
def patch_install_status(request, pk):
    from .enrollment import agent_secret, agent_transport, digest

    if not agent_transport(request):
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    try:
        payload = json.loads(request.read(65537))
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid patch install report"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid patch install report"}, status=400)
    jobs = PatchInstallJob.objects.filter(device__agentcredential__digest=digest(agent_secret(request)))
    with transaction.atomic():
        job = get_object_or_404(jobs.select_for_update(of=("self",)), pk=pk)
        if payload == {"status": "running"}:
            if job.status == "queued":
                job.status = "running"
                job.started_at = timezone.now()
                job.save(update_fields=["status", "started_at"])
            return JsonResponse({"status": job.status})
        if job.status != "running":
            return JsonResponse({"status": job.status})
        if set(payload) != {"results", "reboot_required"} or (
            payload["reboot_required"] is not None and type(payload["reboot_required"]) is not bool
        ) or not valid_results(payload["results"], job.selections):
            return JsonResponse({"error": "Invalid patch installation results"}, status=400)
        results = payload["results"]
        completed = sum(row["status"] in ("installed", "already_installed") for row in results)
        if completed == len(results):
            job.status = "succeeded"
        elif completed:
            job.status = "partial"
        elif all(row["status"] == "skipped" for row in results):
            job.status = "skipped"
        else:
            job.status = "failed"
        job.results = results
        job.reboot_required = payload["reboot_required"]
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "results", "reboot_required", "finished_at"])
    return JsonResponse({"status": job.status})
