import hashlib
import json
import secrets
from io import BytesIO
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.http.request import split_domain_port
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from agent.windows.core.windows_agent import ENROLLMENT_ORIGIN_TRAILER

from .models import AgentCredential, Device, EnrollmentToken
from .scope import current_scope, selected_location, staff_required


def digest(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@staff_required
@require_POST
def create_token(request):
    return render_downloads(request)


@staff_required
@require_safe
def agent_downloads(request):
    return render_downloads(request)


def render_downloads(request):
    context = {
        "agent_version": settings.RMM_WINDOWS_AGENT_VERSION,
    }
    context["customers"] = current_scope(request).customers(request)
    return render(request, "devices/enroll.html", context)


def issue_token(customer, site=None):
    token = secrets.token_urlsafe(32)
    EnrollmentToken.objects.create(
        digest=digest(token), expires_at=timezone.now() + timedelta(minutes=10), customer=customer, site=site,
    )
    return token


@staff_required
@require_POST
def download_enrolled_agent(request, customer_id=None):
    if not agent_transport(request):
        return JsonResponse({"error": "Enrollment download unavailable on this address"}, status=403)
    customer = site = None
    if customer_id is not None:
        customer = get_object_or_404(current_scope(request).customers(request), pk=customer_id)
        site = enrollment_site(request, customer)
    artifact = settings.BASE_DIR / "agent" / "windows" / "dist" / "HomelabRmmAgent.exe"
    try:
        executable = artifact.read_bytes()
    except FileNotFoundError:
        return render(request, "devices/enroll.html", {"download_unavailable": True}, status=404)
    token = None
    filename = "HomelabRmmAgentSetup.exe"
    if customer:
        token = issue_token(customer, site)
        filename = f"HomelabRmmAgentSetup-Customer-{customer.pk}.exe"
    origin = f"{request.scheme}://{request.get_host()}"
    payload = json.dumps({"token": token, "origin": origin}, separators=(",", ":")).encode("ascii")
    return FileResponse(
        BytesIO(executable + payload + len(payload).to_bytes(2, "big") + ENROLLMENT_ORIGIN_TRAILER),
        as_attachment=True, filename=filename,
        content_type="application/octet-stream",
    )


def enrollment_site(request, customer):
    site = selected_location(customer.sites, request.POST.get("site", ""))
    scope_site = current_scope(request).site
    if scope_site and site != scope_site:
        raise Http404("Select the site in the current scope.")
    return site


@staff_required
@require_safe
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


def authenticated_windows_device(request):
    if not agent_transport(request):
        return None
    return Device.objects.filter(
        platform=Device.Platform.WINDOWS, agentcredential__digest=digest(agent_secret(request))
    ).first()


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
        token = EnrollmentToken.objects.select_for_update().filter(
            digest=digest(agent_secret(request)), expires_at__gt=now, used_at__isnull=True, customer__isnull=False,
        ).first()
        if token is None:
            return JsonResponse({"error": "Invalid or expired enrollment token"}, status=401)
        token.used_at = now
        token.save(update_fields=["used_at"])
        device = Device.objects.create(
            platform=Device.Platform.WINDOWS, last_seen=now, last_transport=transport,
            customer_id=token.customer_id, site_id=token.site_id, **fields,
        )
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
