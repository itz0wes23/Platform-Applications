import json
from datetime import timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from agent.windows.updater.release_signature import verify_manifest, version_parts

from .enrollment import agent_secret, agent_transport, digest
from .models import AgentUpdate, Device

PENDING = ("queued", "installing")
FULL_INSTALL_VERSION = (0, 2, 26)
CONFIRMATION_TIMEOUT = timedelta(minutes=15)


def supports_full_install(device):
    try:
        return version_parts(device.updater_version) >= FULL_INSTALL_VERSION
    except ValueError:
        return False


def confirmation_overdue(job):
    return bool(job and job.status == "installing" and job.updated_at <= timezone.now() - CONFIRMATION_TIMEOUT)


def release_files():
    directory = settings.BASE_DIR / "agent" / "windows"
    executable = directory / "release" / "HomelabRmmAgent.exe"
    try:
        envelope = json.loads((directory / "release" / "manifest.json").read_bytes())
        manifest = verify_manifest(envelope, (directory / "updater" / "update-public-key.bin").read_bytes())
        if executable.stat().st_size == manifest["size"]:
            return envelope, manifest, executable
    except (OSError, ValueError, InvalidSignature):
        pass
    return None


def update_pending(job, release):
    if job is None or job.status not in PENDING:
        return False
    if job.status == "installing":
        return not confirmation_overdue(job)
    return bool(
        release and (job.version, job.sha256) == (release[1]["version"], release[1]["sha256"])
    )


def can_update(device, release):
    if not release or device.platform != Device.Platform.WINDOWS:
        return False
    try:
        current = version_parts(device.agent_version)
        target = version_parts(release[1]["version"])
        if target >= FULL_INSTALL_VERSION:
            return supports_full_install(device) and current <= target
        return version_parts("0.2.11") <= current < target
    except ValueError:
        return False


@staff_member_required(login_url="login")
@require_POST
def queue_agent_update(request, pk):
    if not request.is_secure():
        return JsonResponse({"error": "Use the HTTPS dashboard to queue an agent update"}, status=403)
    with transaction.atomic():
        device = get_object_or_404(Device.objects.select_for_update(), pk=pk)
        release = release_files()
        if not can_update(device, release):
            return JsonResponse({"error": "There is no applicable agent release"}, status=409)
        if device.agent_version == release[1]["version"] and device.updater_version == device.agent_version:
            latest = device.agent_updates.order_by("-pk").first()
            if not latest or latest.status == "succeeded":
                return JsonResponse({"error": "This full release is already installed"}, status=409)
        jobs = AgentUpdate.objects.select_for_update().filter(device=device, status__in=PENDING)
        manifest = release[1]
        for job in jobs:
            if update_pending(job, release):
                return redirect("device-detail", pk=device.pk)
            job.status = "superseded"
            job.save(update_fields=["status", "updated_at"])
        AgentUpdate.objects.create(device=device, version=manifest["version"], sha256=manifest["sha256"])
    return redirect("device-detail", pk=device.pk)


def authenticated_device(request):
    if not agent_transport(request):
        return None
    return Device.objects.filter(
        platform=Device.Platform.WINDOWS, agentcredential__digest=digest(agent_secret(request))
    ).first()


@require_GET
@never_cache
def offer_agent_update(request):
    device = authenticated_device(request)
    if device is None:
        return JsonResponse({"error": "A device credential and an enabled agent transport are required"}, status=401)
    updater_version = request.headers.get("X-RMM-Updater-Version", "")
    try:
        advertised = version_parts(updater_version)
    except ValueError:
        advertised = ()
    if advertised >= FULL_INSTALL_VERSION and device.updater_version != updater_version:
        Device.objects.filter(pk=device.pk).update(updater_version=updater_version)
    job = device.agent_updates.filter(status__in=PENDING).order_by("-pk").first()
    release = release_files()
    if not job or not release or (job.version, job.sha256) != (release[1]["version"], release[1]["sha256"]):
        return JsonResponse({"job": None, "agent_version": device.agent_version})
    return JsonResponse({
        "job": job.pk, "release": release[0], "agent_version": device.agent_version,
        "last_seen": device.last_seen.isoformat() if device.last_seen else None,
    })


@require_GET
@never_cache
def download_agent_release(request, pk):
    device = authenticated_device(request)
    if device is None:
        return JsonResponse({"error": "Invalid device credential or transport"}, status=401)
    job = get_object_or_404(AgentUpdate, pk=pk, device=device, status__in=PENDING)
    release = release_files()
    if not release or (job.version, job.sha256) != (release[1]["version"], release[1]["sha256"]):
        return JsonResponse({"error": "The queued release is unavailable"}, status=409)
    return FileResponse(release[2].open("rb"), content_type="application/octet-stream")


@csrf_exempt
@require_POST
@never_cache
def report_agent_update(request, pk):
    device = authenticated_device(request)
    if device is None:
        return JsonResponse({"error": "Invalid device credential or transport"}, status=401)
    try:
        report = json.loads(request.read(8193))
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid update result"}, status=400)
    if not isinstance(report, dict):
        return JsonResponse({"error": "Invalid update result"}, status=400)
    status = report.get("status")
    error = report.get("error", "")
    if status not in ("installing", "failed", "succeeded") or not isinstance(error, str) or len(error) > 500 or "\x00" in error:
        return JsonResponse({"error": "Invalid update result"}, status=400)
    with transaction.atomic():
        job = get_object_or_404(AgentUpdate.objects.select_for_update(), pk=pk, device=device)
        if status == "installing" and job.status not in PENDING:
            return JsonResponse({"error": "This update is no longer queued"}, status=409)
        if status == "succeeded" and device.agent_version != job.version:
            return JsonResponse({"error": "The new agent has not checked in"}, status=409)
        if status == "succeeded" and version_parts(job.version) >= FULL_INSTALL_VERSION and job.status in PENDING:
            if (
                job.status != "installing"
                or request.headers.get("X-RMM-Updater-Version") != job.version
                or not device.last_seen or device.last_seen <= job.updated_at
            ):
                return JsonResponse({"error": "The full installation has not been confirmed"}, status=409)
        if job.status in PENDING:
            job.status = status
            job.error = error
            job.save(update_fields=["status", "error", "updated_at"])
    return JsonResponse({"status": job.status})
