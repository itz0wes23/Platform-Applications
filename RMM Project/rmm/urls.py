from django.contrib.auth import views as auth_views
from django.urls import path

from devices.agent_updates import (
    download_agent_release, offer_agent_update, queue_agent_update, report_agent_update,
)
from devices.enrollment import (
    agent_downloads, check_in, create_token, disable_http_heartbeat, download_enrolled_agent, download_windows_agent, enable_http_heartbeat,
    enroll_agent, http_heartbeat,
)
from devices.views import device_detail, device_list
from devices.inventory import upload_inventory
from devices.patch_discovery import upload_patch_scan
from devices.patch_install import patch_install_status, queue_patch_install
from devices.patch_jobs import patch_job_status, poll_patch_scan, queue_bulk_patch_scan, queue_patch_scan
from devices.reboots import claim_reboot, queue_reboot, report_reboot
from devices.patch_policy import policy_for_agent, policy_page, report_scheduled_run, run_history
from devices.patch_profile_views import assignments_page, profile_editor, profile_windows, profiles_page, schedules_page
from devices.customers import customer_detail, customer_list, move_device
from devices.navigation import change_scope

urlpatterns = [
    path("scope/", change_scope, name="change-scope"),
    path("agent-downloads/", agent_downloads, name="agent-downloads"),
    path("customers/", customer_list, name="customers"),
    path("customers/<int:pk>/", customer_detail, name="customer-detail"),
    path("customers/<int:customer_id>/installer/", download_enrolled_agent, name="customer-installer"),
    path("devices/<int:pk>/location/", move_device, name="move-device"),
    path("patch-policy/", policy_page, name="patch-policy"),
    path("patch-schedules/", schedules_page, name="patch-schedules"),
    path("patch-profiles/", profiles_page, name="patch-profiles"),
    path("patch-profiles/new/", profile_editor, name="patch-profile-new"),
    path("patch-profiles/<int:pk>/", profile_editor, name="patch-profile-edit"),
    path("patch-profiles/<int:pk>/duplicate/", profile_editor, {"duplicate": True}, name="patch-profile-duplicate"),
    path("patch-profiles/assignments/", assignments_page, name="patch-assignments"),
    path("patch-profiles/<int:pk>/assignments/", assignments_page, name="patch-profile-assignments"),
    path("patch-profiles/<int:pk>/windows/", profile_windows, name="patch-profile-windows"),
    path("patch-profiles/<int:pk>/windows/new/", profile_windows, {"new": True}, name="patch-window-new"),
    path("patch-profiles/<int:pk>/windows/<uuid:window_id>/", profile_windows, name="patch-window-edit"),
    path("patch-profiles/<int:pk>/windows/<uuid:window_id>/duplicate/", profile_windows, {"duplicate": True}, name="patch-window-duplicate"),
    path("devices/<int:device_pk>/patch-assignment/", assignments_page, name="device-patch-assignment"),
    path("run-history/", run_history, name="run-history"),
    path("run-history/<int:run>/", run_history, name="scheduled-run"),
    path("api/agent/patch-policy/", policy_for_agent, name="agent-patch-policy"),
    path("api/agent/scheduled-run/", report_scheduled_run, name="agent-scheduled-run"),
    path("devices/download/windows-setup/", download_enrolled_agent, name="download-enrolled-agent"),
    path("devices/download/windows-exe/", download_windows_agent, {"executable": True}, name="download-windows-exe"),
    path("devices/download/windows/", download_windows_agent, name="download-windows-agent"),
    path("devices/<int:pk>/agent-update/", queue_agent_update, name="queue-agent-update"),
    path("api/agent/update-offer/", offer_agent_update, name="agent-update-offer"),
    path("api/agent/updates/<int:pk>/download/", download_agent_release, name="agent-update-download"),
    path("api/agent/updates/<int:pk>/result/", report_agent_update, name="agent-update-result"),
    path("devices/<int:pk>/", device_detail, name="device-detail"),
    path("devices/<int:pk>/reboot/", queue_reboot, name="queue-reboot"),
    path("api/agent/reboot-jobs/claim/", claim_reboot, name="agent-claim-reboot"),
    path("api/agent/reboot-jobs/<int:pk>/result/", report_reboot, name="agent-report-reboot"),
    path("devices/<int:pk>/patch-install/", queue_patch_install, name="queue-patch-install"),
    path("api/agent/patch-install-jobs/<int:pk>/status/", patch_install_status, name="agent-patch-install-status"),
    path("devices/<int:pk>/patch-scan/", queue_patch_scan, name="queue-patch-scan"),
    path("devices/patch-scan/", queue_bulk_patch_scan, name="queue-bulk-patch-scan"),
    path("api/agent/patch-scan-jobs/next/", poll_patch_scan, name="agent-poll-patch-scan"),
    path("api/agent/patch-scan-jobs/<int:pk>/status/", patch_job_status, name="agent-patch-job-status"),
    path("api/agent/patch-scan/", upload_patch_scan, name="agent-patch-scan"),
    path("api/agent/inventory/", upload_inventory, name="agent-inventory"),
    path("devices/enroll/", create_token, name="enroll-device"),
    path("api/agent/enroll/", enroll_agent, name="agent-enroll"),
    path("api/agent/enable-http-heartbeat/", enable_http_heartbeat, name="agent-enable-http-heartbeat"),
    path("api/agent/disable-http-heartbeat/", disable_http_heartbeat, name="agent-disable-http-heartbeat"),
    path("api/agent/http-heartbeat/", http_heartbeat, name="agent-http-heartbeat"),
    path("api/agent/check-in/", check_in, name="agent-check-in"),
    path("", device_list, name="devices"),
    path("sign-in/", auth_views.LoginView.as_view(template_name="devices/login.html"), name="login"),
    path("sign-out/", auth_views.LogoutView.as_view(), name="logout"),
]
