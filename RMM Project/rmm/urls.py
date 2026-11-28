from django.contrib.auth import views as auth_views
from django.urls import path

from devices.agent_updates import (
    download_agent_release, offer_agent_update, queue_agent_update, report_agent_update,
)
from devices.enrollment import (
    check_in, create_token, disable_http_heartbeat, download_enrolled_agent, download_windows_agent, enable_http_heartbeat,
    enroll_agent, http_heartbeat,
)
from devices.views import device_detail, device_list
from devices.inventory import upload_inventory
from devices.patch_discovery import upload_patch_scan
from devices.patch_install import patch_install_status, queue_patch_install
from devices.patch_jobs import patch_job_status, poll_patch_scan, queue_patch_scan

urlpatterns = [
    path("devices/download/windows-setup/", download_enrolled_agent, name="download-enrolled-agent"),
    path("devices/download/windows-exe/", download_windows_agent, {"executable": True}, name="download-windows-exe"),
    path("devices/download/windows/", download_windows_agent, name="download-windows-agent"),
    path("devices/<int:pk>/agent-update/", queue_agent_update, name="queue-agent-update"),
    path("api/agent/update-offer/", offer_agent_update, name="agent-update-offer"),
    path("api/agent/updates/<int:pk>/download/", download_agent_release, name="agent-update-download"),
    path("api/agent/updates/<int:pk>/result/", report_agent_update, name="agent-update-result"),
    path("devices/<int:pk>/", device_detail, name="device-detail"),
    path("devices/<int:pk>/patch-install/", queue_patch_install, name="queue-patch-install"),
    path("api/agent/patch-install-jobs/<int:pk>/status/", patch_install_status, name="agent-patch-install-status"),
    path("devices/<int:pk>/patch-scan/", queue_patch_scan, name="queue-patch-scan"),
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
