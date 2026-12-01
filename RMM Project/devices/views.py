from datetime import timedelta

from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .agent_updates import can_update, confirmation_overdue, release_files, supports_full_install, update_pending
from .customers import DeviceLocationForm
from .enrollment import agent_transport
from .models import Device, RebootJob, ScheduledPatchRun
from .patch_install import ACTIVE, patch_install_blocker, result_key
from .patch_jobs import SCAN_TIMEOUT, dispatcher_ready, supports_scan_jobs
from .patch_profiles import ProfileResolver
from .patch_profile_views import device_schedule
from .patch_policy import DAYS
from .reboots import QUEUE_TIMEOUT, RUN_TIMEOUT, supports_reboots
from .scope import current_scope, resolve_scope, scoped_devices, staff_required


@staff_required
def device_list(request):
    query = request.GET.get("q", "").strip()[:255]
    platform = request.GET.get("platform", "")
    if platform not in Device.Platform.values:
        platform = ""

    scope = current_scope(request)
    devices = scoped_devices(request, Device.objects.select_related("customer", "site"))
    if "customer" in request.GET or "site" in request.GET:
        # Keep old device filter links usable within the current session scope.
        legacy_scope = resolve_scope(request, request.GET.get("customer", ""), request.GET.get("site", ""))
        devices = legacy_scope.devices(request, devices)
    else:
        legacy_scope = scope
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
        "selected_customer": scope.customer or legacy_scope.customer,
        "legacy_customer": request.GET.get("customer", ""),
        "legacy_site": request.GET.get("site", ""),
        "selected_platform": platform,
        "platforms": Device.Platform.choices,
    })


@staff_required
def device_detail(request, pk):
    device = get_object_or_404(scoped_devices(request, Device.objects.select_related(
        "customer", "site", "devicepatchconfiguration",
    )), pk=pk)
    release = release_files()
    job = device.agent_updates.order_by("-pk").first()
    tab = request.GET.get("tab", "overview")
    if tab not in ("overview", "asset", "patches", "schedules"):
        tab = "overview"
    reboot_job = device.reboot_jobs.order_by("-pk").first() if tab == "overview" else None
    now = timezone.now()
    reboot_status = reboot_job.status if reboot_job else ""
    if reboot_job and (
        (reboot_status == "queued" and reboot_job.queued_at <= now - QUEUE_TIMEOUT)
        or (reboot_status == "running" and reboot_job.started_at and reboot_job.started_at <= now - RUN_TIMEOUT)
    ):
        reboot_status = "expired"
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
            and scan_job.started_at <= now - SCAN_TIMEOUT
        )
        installed = [
            {**update, "installed_at": parse_datetime(update["installed_at"]) if update.get("installed_at") else None}
            for update in device.installed_updates
        ]
        installed.sort(key=lambda update: (update["installed_at"] is not None, update["installed_at"]), reverse=True)
    effective = ProfileResolver([device]).resolve(device) if tab in ("patches", "schedules") else None
    if tab == "schedules":
        device.latest_patch_run = ScheduledPatchRun.objects.filter(device=device).order_by("-finished_at", "-pk").first()
    return render(request, "devices/detail.html", {
        "device": device,
        "location_form": DeviceLocationForm(initial={"customer": device.customer_id, "site": device.site_id}) if tab == "overview" else None,
        "inventory": device.inventory,
        "tab": tab,
        "installed_updates": installed,
        "effective_patch": effective,
        "patch_schedule": device_schedule(device, effective, now) if tab == "schedules" else None,
        "days": list(enumerate(DAYS)) if tab == "schedules" else [],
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
        "reboot_job": reboot_job,
        "reboot_status": reboot_status,
        "reboot_modes": RebootJob.Mode.choices[::-1],
        "can_request_reboot": agent_transport(request) and supports_reboots(device),
        "agent_update": job,
        "agent_update_overdue": confirmation_overdue(job),
        "full_install_supported": supports_full_install(device),
        "agent_release": release[1] if release else None,
        "can_update_agent": agent_transport(request) and can_update(device, release) and not update_pending(job, release)
        and (device.updater_version != device.agent_version or device.agent_version != release[1]["version"]
             or bool(job and job.status != "succeeded")),
        "online_cutoff": now - timedelta(minutes=3),
        "patch_scan_cutoff": now - timedelta(hours=36),
    })
