from datetime import timedelta

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import get_object_or_404, render

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .agent_updates import can_update, confirmation_overdue, release_files, supports_full_install, update_pending
from .models import Device
from .patch_install import ACTIVE, patch_install_blocker, result_key
from .patch_jobs import SCAN_TIMEOUT, dispatcher_ready, supports_scan_jobs


@staff_member_required(login_url="login")
def device_list(request):
    query = request.GET.get("q", "").strip()[:255]
    platform = request.GET.get("platform", "")
    if platform not in Device.Platform.values:
        platform = ""

    devices = Device.objects.all()
    total_devices = devices.count()
    now = timezone.now()
    patch_scan_cutoff = now - timedelta(hours=36)
    fresh_scans = devices.filter(patch_scan_at__gt=patch_scan_cutoff, patch_scan_error="")
    devices_with_updates = fresh_scans.exclude(available_updates=[]).count()
    if query:
        devices = devices.filter(hostname__icontains=query)
    if platform:
        devices = devices.filter(platform=platform)

    return render(request, "devices/index.html", {
        "devices": devices,
        "online_cutoff": now - timedelta(minutes=3),
        "patch_scan_cutoff": patch_scan_cutoff,
        "devices_with_updates": devices_with_updates,
        "total_devices": total_devices,
        "query": query,
        "selected_platform": platform,
        "platforms": Device.Platform.choices,
        "time_zone": settings.TIME_ZONE,
        "dashboard_version": settings.RMM_DASHBOARD_VERSION,
    })


@staff_member_required(login_url="login")
def device_detail(request, pk):
    device = get_object_or_404(Device, pk=pk)
    release = release_files()
    job = device.agent_updates.order_by("-pk").first()
    tab = request.GET.get("tab", "overview")
    if tab not in ("overview", "asset", "patches"):
        tab = "overview"
    reboot_signals = device.reboot_status.values()
    reboot_required = (
        True if any(value is True for value in reboot_signals)
        else False if device.reboot_status and all(value is False for value in reboot_signals)
        else None
    )
    installed = []
    scan_job = None
    install_job = None
    install_rows = []
    install_blocker = None
    scan_job_timed_out = False
    if tab == "patches":
        scan_job = device.patch_scan_jobs.order_by("-pk").first()
        install_job = device.patch_install_jobs.order_by("-pk").first()
        install_blocker = patch_install_blocker(device)
        if install_job and install_job.status in ACTIVE:
            install_blocker = "A patch installation is already queued or running."
        if install_job:
            results = {result_key(row): row for row in install_job.results}
            install_rows = [(update, results.get(result_key(update))) for update in install_job.selections]
        scan_job_timed_out = bool(
            scan_job and scan_job.status == "running" and scan_job.started_at
            and scan_job.started_at <= timezone.now() - SCAN_TIMEOUT
        )
        installed = [
            {**update, "installed_at": parse_datetime(update["installed_at"]) if update.get("installed_at") else None}
            for update in device.installed_updates
        ]
        installed.sort(key=lambda update: (update["installed_at"] is not None, update["installed_at"]), reverse=True)
    return render(request, "devices/detail.html", {
        "device": device,
        "inventory": device.inventory,
        "tab": tab,
        "installed_updates": installed,
        "scan_job": scan_job,
        "install_job": install_job,
        "install_rows": install_rows,
        "can_install": tab == "patches" and install_blocker is None,
        "install_blocker": install_blocker,
        "scan_job_timed_out": scan_job_timed_out,
        "can_scan_now": supports_scan_jobs(device),
        "scan_dispatcher_ready": dispatcher_ready(device),
        "scan_in_progress": scan_job and scan_job.status in ("queued", "running") and not scan_job_timed_out,
        "reboot_required": reboot_required,
        "agent_update": job,
        "agent_update_overdue": confirmation_overdue(job),
        "full_install_supported": supports_full_install(device),
        "agent_release": release[1] if release else None,
        "can_update_agent": request.is_secure() and can_update(device, release) and not update_pending(job, release)
        and (device.updater_version != device.agent_version or device.agent_version != release[1]["version"]
             or bool(job and job.status != "succeeded")),
        "online_cutoff": timezone.now() - timedelta(minutes=3),
        "patch_scan_cutoff": timezone.now() - timedelta(hours=36),
        "dashboard_version": settings.RMM_DASHBOARD_VERSION,
    })
