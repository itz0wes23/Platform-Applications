from urllib.parse import urlencode

from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import Site
from .scope import SESSION_KEY, authorized_customers, current_scope, is_platform_staff, location_id, resolve_scope, staff_required


# Each live entry owns its related routes and provides a safe destination after a scope change.
NAVIGATION = (
    ("Management", "▦", (
        ("Dashboard", None, ()),
        ("Customers", "customers", ("customer-detail", "customer-installer")),
        ("Devices", "devices", ("device-detail", "move-device", "queue-patch-scan",
                                "queue-bulk-patch-scan", "queue-patch-install", "queue-reboot",
                                "queue-agent-update", "device-patch-assignment")),
        ("Monitoring", None, ()),
    )),
    ("Patch Management", "⬡", (
        ("Patches", None, ()),
        ("Patch Profiles", "patch-profiles", ("patch-profile-new", "patch-profile-edit", "patch-profile-duplicate",
                                             "patch-assignments", "patch-profile-assignments", "patch-profile-windows",
                                             "patch-window-new", "patch-window-edit", "patch-window-duplicate")),
        ("Patch Schedules", "patch-schedules", ("patch-policy",)),
        ("Patch History", "run-history", ("scheduled-run",)),
    )),
    ("Automation", "▷", (
        ("Script Repository", None, ()),
        ("Scheduled Tasks", None, ()),
        ("Execution History", None, ()),
    )),
    ("Reporting", "▤", (
        ("Reports", None, ()),
        ("Asset Inventory", None, ()),
        ("Patch Compliance", None, ()),
    )),
    ("Administration", "⚙", (
        ("Users", None, ()),
        ("Roles and Permissions", None, ()),
        ("Agent Downloads", "agent-downloads", ("enroll-device", "download-enrolled-agent",
                                              "download-windows-exe", "download-windows-agent")),
        ("Agent Updates", None, ()),
        ("Audit Logs", None, ()),
        ("Settings", None, ()),
    )),
)
SCOPE_DESTINATIONS = {route for _, _, entries in NAVIGATION for _, route, _ in entries if route}
SUBPAGES = {
    "customer-detail": "Customer details", "device-detail": "Device details",
    "scheduled-run": "Scheduled run", "move-device": "Device location",
    "queue-bulk-patch-scan": "Patch scan", "queue-reboot": "Restart",
    "queue-patch-install": "Patch installation",
    "patch-profile-new": "Create profile", "patch-profile-edit": "Profile configuration",
    "patch-profile-duplicate": "Duplicate profile", "patch-assignments": "Assignments",
    "patch-profile-assignments": "Assignments", "device-patch-assignment": "Patch assignment",
    "patch-profile-windows": "Scheduling windows", "patch-window-new": "Add window",
    "patch-window-edit": "Edit window", "patch-window-duplicate": "Duplicate window",
}


def shell_context(request):
    if not is_platform_staff(request.user):
        return {}
    scope = current_scope(request)
    page = request.resolver_match.url_name if request.resolver_match else None
    groups = []
    active_entry = None
    for label, icon, entries in NAVIGATION:
        items = []
        for title, route, children in entries:
            active = bool(route and (route == page or page in children))
            item = {"label": title, "route": route, "url": reverse(route) if route else "",
                    "active": active, "current": route is not None and route == page}
            items.append(item)
            if active:
                active_entry = item
        groups.append({
            "label": label,
            "icon": icon,
            "items": items,
            "open": label in ("Management", "Patch Management") or any(item["active"] for item in items),
        })
    return {
        "shell_scope": scope,
        "shell_target": page if page in ("customer-detail", "device-detail") else "",
        "shell_target_pk": request.resolver_match.kwargs.get("pk") if request.resolver_match else None,
        "shell_customers": authorized_customers(request).prefetch_related("sites"),
        "shell_sites": scope.customer.sites.all() if scope.customer else Site.objects.none(),
        "shell_groups": groups,
        "shell_active": active_entry,
        "shell_destination": active_entry["route"] if active_entry else "devices",
        "shell_subpage": SUBPAGES.get(page, ""),
        "dashboard_version": settings.RMM_DASHBOARD_VERSION,
    }


@staff_required
@require_POST
def change_scope(request):
    site_value = request.POST.get("site", "")
    if "scope" in request.POST:
        customer_value, separator, site_value = request.POST["scope"].partition("/")
        if separator and not site_value:
            raise Http404("Invalid location.")
    elif "customer" in request.POST:
        customer_value = request.POST["customer"]
    else:
        customer = current_scope(request).customer
        customer_value = str(customer.pk) if customer else ""
    scope = resolve_scope(request, customer_value, site_value)
    request.session[SESSION_KEY] = [scope.customer.pk if scope.customer else None, scope.site.pk if scope.site else None]
    destination = request.POST.get("destination")
    target = request.POST.get("target")
    if target in ("customer-detail", "device-detail") and request.POST.get("target_pk"):
        try:
            pk = location_id(request.POST["target_pk"])
        except Http404:
            pk = None
        records = scope.customers(request) if target == "customer-detail" else scope.devices(request)
        if pk and records.filter(pk=pk).exists():
            url = reverse(target, args=[pk])
            tab = request.POST.get("tab")
            if tab in ("overview", "sites", "devices", "settings", "asset", "patches", "schedules"):
                url += "?" + urlencode({"tab": tab})
            return redirect(url)
    return redirect(destination if destination in SCOPE_DESTINATIONS else "devices")
