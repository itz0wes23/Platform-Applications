import hashlib
import json
import secrets
from io import BytesIO
from datetime import timedelta

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.http.request import split_domain_port
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from agent.windows.core.windows_agent import ENROLLMENT_TRAILER, ENROLLMENT_TOKEN_LENGTH

from .models import AgentCredential, Device, EnrollmentToken


def digest(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@staff_member_required(login_url="login")
@require_POST
@never_cache
def create_token(request):
    context = {
        "agent_version": settings.RMM_WINDOWS_AGENT_VERSION,
        "dashboard_version": settings.RMM_DASHBOARD_VERSION,
    }
    if request.POST.get("action") == "manual-token":
        if not agent_transport(request):
            return render(request, "devices/enroll.html", context, status=403)
        context["token"] = issue_token()
    return render(request, "devices/enroll.html", context)


def issue_token():
    token = secrets.token_urlsafe(32)
    EnrollmentToken.objects.create(
        digest=digest(token), expires_at=timezone.now() + timedelta(minutes=10)
    )
    return token


@staff_member_required(login_url="login")
@require_POST
@never_cache
def download_enrolled_agent(request):
    if not agent_transport(request):
        return JsonResponse({"error": "Enrollment download unavailable on this address"}, status=403)
    artifact = settings.BASE_DIR / "agent" / "windows" / "dist" / "HomelabRmmAgent.exe"
    try:
        executable = artifact.read_bytes()
    except FileNotFoundError:
        return render(request, "devices/enroll.html", {"download_unavailable": True}, status=404)
    token = issue_token().encode("ascii")
    assert len(token) == ENROLLMENT_TOKEN_LENGTH
    return FileResponse(
        BytesIO(executable + token + ENROLLMENT_TRAILER),
        as_attachment=True, filename="HomelabRmmAgentSetup.exe",
        content_type="application/octet-stream",
    )


@staff_member_required(login_url="login")
@require_safe
@never_cache
def download_windows_agent(request, executable=False):
    agent_dir = settings.BASE_DIR / "agent" / "windows"
    artifact = agent_dir / "dist" / "HomelabRmmAgent.exe" if executable else agent_dir / "core" / "windows_agent.py"
    try:
        handle = artifact.open("rb")
    except FileNotFoundError:
        return render(request, "devices/enroll.html", {"download_unavailable": True}, status=404)
    return FileResponse(
        handle, as_attachment=True, filename=artifact.name, content_type="application/octet-stream"
    )


def agent_transport(request):
    if request.is_secure():
        return "HTTPS"
    host, _ = split_domain_port(request.get_host())
    if settings.RMM_HTTP_LAN_IP and host == settings.RMM_HTTP_LAN_IP:
        return "HTTP"
    return None


def read_device(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    fields = {}
    for name, limit in (("hostname", 255), ("os_version", 100), ("agent_version", 32)):
        value = data.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
            return None
        fields[name] = value.strip()
    uptime = data.get("uptime_seconds")
    if type(uptime) is int and 0 <= uptime <= (2**64 - 1) // 1000:
        fields["uptime_seconds"] = uptime
    return fields


def agent_secret(request):
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value.isascii() and 1 <= len(value) <= 128:
        return value
    return ""


@csrf_exempt
@require_POST
@never_cache
def enroll_agent(request):
    transport = agent_transport(request)
    if not transport:
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    fields = read_device(request)
    if fields is None:
        return JsonResponse({"error": "Invalid device information"}, status=400)
    now = timezone.now()
    with transaction.atomic():
        used = EnrollmentToken.objects.filter(
            digest=digest(agent_secret(request)), expires_at__gt=now, used_at__isnull=True
        ).update(used_at=now)
        if not used:
            return JsonResponse({"error": "Invalid or expired enrollment token"}, status=401)
        device = Device.objects.create(platform=Device.Platform.WINDOWS, last_seen=now, last_transport=transport, **fields)
        credential = secrets.token_urlsafe(32)
        AgentCredential.objects.create(device=device, digest=digest(credential))
    return JsonResponse({"device_id": device.pk, "credential": credential}, status=201)


@csrf_exempt
@require_POST
@never_cache
def check_in(request):
    transport = agent_transport(request)
    if not transport:
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    fields = read_device(request)
    if fields is None:
        return JsonResponse({"error": "Invalid device information"}, status=400)
    updated = Device.objects.filter(agentcredential__digest=digest(agent_secret(request))).update(
        last_seen=timezone.now(), last_transport=transport, **fields
    )
    if not updated:
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    return JsonResponse({"status": "ok"})


@csrf_exempt
@require_POST
@never_cache
def enable_http_heartbeat(request):
    if not request.is_secure() or not settings.RMM_HTTP_LAN_IP:
        return JsonResponse({"error": "HTTP heartbeat is unavailable"}, status=403)
    secret = secrets.token_urlsafe(32)
    updated = AgentCredential.objects.filter(digest=digest(agent_secret(request))).update(
        heartbeat_digest=digest(secret)
    )
    if not updated:
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    return JsonResponse({
        "origin": f"http://{settings.RMM_HTTP_LAN_IP}:8000",
        "credential": secret,
    })


@csrf_exempt
@require_POST
@never_cache
def http_heartbeat(request):
    host, _ = split_domain_port(request.get_host())
    if request.is_secure() or not settings.RMM_HTTP_LAN_IP or host != settings.RMM_HTTP_LAN_IP:
        return JsonResponse({"error": "HTTP heartbeat is unavailable"}, status=403)
    updated = Device.objects.filter(
        agentcredential__heartbeat_digest=digest(agent_secret(request))
    ).update(last_seen=timezone.now(), last_transport="HTTP")
    if not updated:
        return JsonResponse({"error": "Invalid heartbeat credential"}, status=401)
    return JsonResponse({"status": "ok"})


@csrf_exempt
@require_POST
@never_cache
def disable_http_heartbeat(request):
    if not request.is_secure():
        return JsonResponse({"error": "HTTPS required"}, status=403)
    updated = AgentCredential.objects.filter(digest=digest(agent_secret(request))).update(
        heartbeat_digest=None
    )
    if not updated:
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    return JsonResponse({"status": "ok"})
