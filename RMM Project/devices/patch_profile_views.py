from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_http_methods

from agent.windows.services.patch_recurrence import ADVANCED_SCHEMA, legacy_windows, occurrences, preview_windows, schedule_deadlines

from .models import Device, PatchAssignment, PatchInstallJob, PatchProfile, ScheduledPatchRun, Site
from .patch_forms import AssignmentForm, DeviceClassForm, ProfileForm, ScheduleWindowForm
from .patch_policy import DAYS, SCHEDULES, schedule_rows
from .patch_profile_changes import change_assignment, change_device_class, change_profile, create_profile
from .patch_profiles import REMOVE_OVERRIDE, AssignmentTarget, ProfileResolver
from .scope import current_scope, location_id, scoped_devices, staff_required


def windows_devices(request):
    return scoped_devices(request).filter(platform=Device.Platform.WINDOWS).select_related(
        "customer", "site", "devicepatchconfiguration",
    )


def visible_assignments(request):
    scope = current_scope(request)
    if not scope.customer:
        return PatchAssignment.objects.all()
    conditions = (
        Q(device_id__in=scoped_devices(request).values("pk"))
        | Q(customer=scope.customer)
        | Q(device=None, customer=None, site=None)
    )
    return PatchAssignment.objects.filter(conditions | (
        Q(site=scope.site) if scope.site else Q(site__customer=scope.customer)
    ))


def source_label(target, device):
    if target is None:
        return "—"
    return {
        "device": "Device", "site": f"Site · {device.site}", "customer": f"Customer · {device.customer}", "system": "System",
    }[target.level]


def delivery_label(device, effective):
    delivery = getattr(device, "devicepatchconfiguration", None)
    if effective.configuration.get("schema") == ADVANCED_SCHEMA and (
        not delivery or delivery.scheduler_schema < ADVANCED_SCHEMA
    ):
        return "Agent upgrade required"
    if not delivery or delivery.delivered_at is None:
        return "Awaiting delivery"
    if delivery.identity != effective.identity or delivery.configuration != effective.configuration:
        return "Change awaiting delivery"
    if delivery.apply_error:
        return "Application failed"
    if delivery.applied_version == delivery.version and delivery.applied_at:
        return "Application confirmed"
    if delivery.acknowledged_version == delivery.delivered_version:
        return "Acknowledged"
    return "Offered · awaiting acknowledgement"


def page_of(request, rows):
    params = request.GET.copy()
    params.pop("page", None)
    return Paginator(rows, 40).get_page(request.GET.get("page")), params.urlencode()


@staff_required
@require_GET
def profiles_page(request):
    scope = current_scope(request)
    query = request.GET.get("q", "").strip()[:120]
    status = request.GET.get("status", "")
    sort = request.GET.get("sort", "name")
    profiles = PatchProfile.objects.order_by("-updated_at" if sort == "modified" else "name", "pk")
    if scope.customer:
        profiles = profiles.filter(pk__in=visible_assignments(request).values("profile_id"))
    if query:
        profiles = profiles.filter(Q(name__icontains=query) | Q(description__icontains=query))
    if status == "archived":
        profiles = profiles.filter(archived_at__isnull=False)
    elif status in ("enabled", "disabled"):
        profiles = profiles.filter(archived_at__isnull=True, enabled=(status == "enabled"))

    devices = list(windows_devices(request))
    resolver = ProfileResolver(devices)
    counts = Counter()
    for device in devices:
        effective = resolver.resolve(device)
        if effective.profile_id:
            counts[effective.profile_id, effective.status] += 1
    rules = Counter()
    for rule in visible_assignments(request).exclude(profile=None):
        ancestor = bool(scope.customer and (
            AssignmentTarget.from_assignment(rule).level == "system" or (scope.site and rule.customer_id)
        ))
        rules[rule.profile_id, "ancestor" if ancestor else "local"] += 1
    rows = [
        {
            "profile": profile,
            "direct": counts[profile.pk, "direct"],
            "inherited": counts[profile.pk, "inherited"],
            "ancestor_rules": rules[profile.pk, "ancestor"],
            "local_rules": rules[profile.pk, "local"],
            "schedules": schedule_rows({**profile.configuration, "schema": profile.configuration_schema}),
        }
        for profile in profiles
    ]
    page, filters = page_of(request, rows)
    return render(request, "devices/patch_profiles.html", {
        "page": page, "filters": filters, "query": query, "status": status, "sort": sort, "days": list(enumerate(DAYS)),
    })


def may_view_profile(request, profile):
    if current_scope(request).customer and not visible_assignments(request).filter(profile=profile).exists():
        raise Http404("Profile is outside the current scope.")


def preview_display(request, review):
    ids = [item.device_id for item in review["impacts"] if item.changed or item.overridden]
    names = dict(scoped_devices(request).filter(pk__in=ids).values_list("pk", "hostname"))
    return [
        {
            "name": names[item.device_id], "impact": item,
            "before": schedule_rows(item.before.configuration), "after": schedule_rows(item.after.configuration),
        }
        for item in review["impacts"] if item.device_id in names
    ]


@staff_required
@require_http_methods(["GET", "POST"])
def profile_editor(request, pk=None, duplicate=False):
    profile = get_object_or_404(PatchProfile, pk=pk) if pk is not None else None
    editing = profile is not None and not duplicate
    scoped = current_scope(request).customer is not None
    advanced = profile is not None and profile.configuration_schema == ADVANCED_SCHEMA
    if profile:
        may_view_profile(request, profile)
    if scoped and (not editing or request.method == "POST"):
        raise PermissionDenied("Switch to All Customers to edit shared profiles.")
    archive = request.POST.get("intent") == "archive"
    form = ProfileForm(
        request.POST if request.method == "POST" and not archive else None, profile=profile, duplicate=duplicate,
    )
    review = None
    summary = None
    operation_error = ""
    archive_at = request.POST.get("archive_at") or timezone.now().replace(microsecond=0).isoformat()
    if request.method == "POST" and (archive or form.is_valid()):
        try:
            if archive:
                if not editing or profile.archived_at:
                    raise ValidationError("Select an active profile to archive.")
                fields = {"archived_at": datetime.fromisoformat(archive_at)}
                if timezone.is_naive(fields["archived_at"]):
                    raise ValueError
            else:
                if editing and profile.archived_at:
                    raise ValidationError("Duplicate this archived profile to make changes.")
                fields = form.profile_fields()
                if advanced:
                    configuration = profile.configuration
                    fields["configuration_schema"] = ADVANCED_SCHEMA
                    fields["configuration"] = {
                        **configuration,
                        "timezone": fields["configuration"]["timezone"], "scope": fields["configuration"]["scope"],
                        "windows": [
                            {**window, "id": str(uuid4())} if duplicate else window for window in configuration["windows"]
                        ],
                    }
                summary = fields["configuration"]
            token = request.POST.get("review")
            if editing:
                review = change_profile(
                    request, profile.pk, fields, token=token or None, confirm=request.POST.get("confirm") == "yes",
                )
            if (editing and token) or (not editing and request.POST.get("commit") == "yes"):
                if not editing:
                    profile = create_profile(request, **fields)
                messages.success(request, "Patch profile archived." if archive else "Patch profile saved.")
                return redirect("patch-profile-edit", pk=profile.pk)
        except (ValidationError, ValueError) as error:
            operation_error = " ".join(error.messages) if isinstance(error, ValidationError) else "Invalid archive date."
    return render(request, "devices/patch_profile_editor.html", {
        "profile": profile, "editing": editing, "duplicate": duplicate, "form": form, "review": review,
        "preview_rows": preview_display(request, review) if review else [], "summary": summary,
        "summary_rows": schedule_rows({**summary, "schema": ADVANCED_SCHEMA} if advanced else summary) if summary else [],
        "days": list(enumerate(DAYS)), "advanced": advanced,
        "window_rows": schedule_rows({**profile.configuration, "schema": ADVANCED_SCHEMA}) if advanced else [],
        "archive": archive, "archive_at": archive_at, "read_only": scoped or bool(editing and profile.archived_at),
        "operation_error": operation_error,
    })


def weekly_schedule(configuration):
    if not configuration.get("windows"):
        return [], []
    start = timezone.now()
    end = start + timedelta(days=7)
    zone = ZoneInfo(configuration["timezone"])
    slots = preview_windows(configuration, start, end)
    active = []
    overlaps = set()
    for instant, window in slots:
        active = [(until, other) for until, other in active if until > instant]
        for _, other in active:
            if other["id"] != window["id"] and (window["kind"] != "scan" or other["kind"] != "scan"):
                overlaps.add(tuple(sorted((window["name"], other["name"]))))
        active.append((schedule_deadlines(window, instant)[0], window))
    return [(instant.astimezone(zone), window) for instant, window in slots[:100]], sorted(overlaps)


@staff_required
@require_http_methods(["GET", "POST"])
def profile_windows(request, pk, window_id=None, duplicate=False, new=False):
    profile = get_object_or_404(PatchProfile, pk=pk)
    may_view_profile(request, profile)
    scoped = current_scope(request).customer is not None
    if request.method == "POST" and (scoped or profile.archived_at):
        raise PermissionDenied("Switch to All Customers and select an active profile to edit windows.")
    advanced = profile.configuration_schema == ADVANCED_SCHEMA
    configuration = profile.configuration
    windows = configuration.get("windows", []) if advanced else legacy_windows(profile.pk, configuration)
    current = next((window for window in windows if window["id"] == str(window_id)), None) if window_id else None
    if window_id and current is None:
        raise Http404("Scheduling window was not found.")
    if (new or window_id) and not advanced:
        raise Http404("Enable advanced scheduling before managing individual windows.")
    action = request.POST.get("intent", "window")
    form = None
    review = None
    error = ""
    if new or window_id:
        kind = request.GET.get("kind", "scan")
        form = ScheduleWindowForm(
            request.POST if request.method == "POST" and action == "window" else None,
            window=current, kind=kind if kind in SCHEDULES else "scan",
            initial_id=uuid4() if new or duplicate else window_id, duplicate=duplicate,
        )
    if request.method == "POST":
        try:
            fields = None
            if action == "promote" and not advanced:
                fields = {"configuration_schema": ADVANCED_SCHEMA, "configuration": {
                    "timezone": configuration.get("timezone", "Europe/London"),
                    "scope": configuration.get("scope", "security"), "schedules": configuration.get("schedules", {}),
                    "windows": windows,
                }}
            elif action == "restore_legacy" and advanced:
                fields = {"configuration_schema": 1, "configuration": {
                    "timezone": configuration["timezone"], "scope": configuration["scope"],
                    "schedules": configuration.get("schedules", {}),
                }}
            elif action == "delete" and current and not duplicate:
                fields = {"configuration": {**configuration, "windows": [w for w in windows if w["id"] != current["id"]]}}
            elif action == "window" and form and form.is_valid():
                proposed = form.cleaned_data["window"]
                if new or duplicate:
                    next_windows = [*windows, proposed]
                else:
                    if proposed["id"] != current["id"]:
                        raise ValidationError("A scheduling window ID cannot change.")
                    next_windows = [proposed if w["id"] == current["id"] else w for w in windows]
                fields = {"configuration": {**configuration, "windows": next_windows}}
            if fields:
                token = request.POST.get("review")
                try:
                    review = change_profile(
                        request, pk, fields, token=token or None, confirm=request.POST.get("confirm") == "yes",
                    )
                except ValidationError as exception:
                    if not token:
                        raise
                    error = " ".join(exception.messages)
                    review = change_profile(request, pk, fields)
                else:
                    if token:
                        messages.success(request, "Patch scheduling windows saved.")
                        return redirect("patch-profile-windows", pk=pk)
                configuration = fields["configuration"]
                windows = configuration.get("windows", [])
        except ValidationError as exception:
            error = " ".join(exception.messages)
    display = {**configuration, "windows": windows, "schema": ADVANCED_SCHEMA}
    week, conflicts = weekly_schedule(display)
    rows = schedule_rows(display)
    return render(request, "devices/patch_windows.html", {
        "profile": profile, "advanced": advanced, "current": current, "duplicate": duplicate, "new": new,
        "read_only": scoped or bool(profile.archived_at), "form": form, "action": action, "error": error,
        "review": review, "preview_rows": preview_display(request, review) if review else [],
        "days": list(enumerate(DAYS)), "window_sections": [
            (key, title, [row for row in rows if row[0] == key]) for key, title in SCHEDULES.items()
        ],
        "week": week, "conflicts": conflicts, "schedule_timezone": configuration.get("timezone"),
    })


def assignment_options(request):
    scope = current_scope(request)
    choices = []
    if not scope.customer:
        choices.append(("system", "System default"))
    if not scope.site:
        choices.extend((f"customer:{customer.pk}", f"Customer · {customer}") for customer in scope.customers(request))
    sites = Site.objects.select_related("customer")
    if scope.site:
        sites = sites.filter(pk=scope.site.pk)
    elif scope.customer:
        sites = sites.filter(customer=scope.customer)
    choices.extend((f"site:{site.pk}", f"Site · {site.customer} / {site}") for site in sites)
    choices.extend(
        (f"device:{device.pk}", f"Device · {device.hostname} ({device.customer or 'No customer'})")
        for device in windows_devices(request)
    )
    return choices


def rule_target_value(rule):
    target = AssignmentTarget.from_assignment(rule)
    return f"{target.level}:{target.pk}" if target.pk else target.level


@staff_required
@require_http_methods(["GET", "POST"])
def assignments_page(request, pk=None, device_pk=None):
    profile = get_object_or_404(PatchProfile, pk=pk) if pk is not None else None
    device = get_object_or_404(windows_devices(request), pk=device_pk) if device_pk is not None else None
    if profile:
        may_view_profile(request, profile)
    targets = [(f"device:{device.pk}", device.hostname)] if device else assignment_options(request)
    target_labels = dict(targets)
    options = PatchProfile.objects.filter(archived_at__isnull=True).order_by("name")
    rules = visible_assignments(request).select_related("device", "site__customer", "customer", "profile")
    if profile:
        rules = rules.filter(profile=profile)
    if device:
        rules = rules.filter(device=device)
    rules = [(rule, rule_target_value(rule)) for rule in rules.order_by("pk")]
    initial = {"decision": str(profile.pk) if profile and not profile.archived_at else "inherit"}
    selected_target = request.GET.get("target")
    initial["target"] = selected_target if selected_target in target_labels else (targets[0][0] if targets else "")
    initial["device_class"] = request.GET.get("device_class", "")
    for rule, value in rules:
        if value == initial["target"] and rule.device_class == initial["device_class"]:
            if rule.profile_id and not rule.profile.archived_at:
                initial["decision"] = str(rule.profile_id)
            elif rule.profile_id is None:
                initial["decision"] = "disable"
            break
    post = request.POST if request.method == "POST" else None
    edit_class = device is not None and post is not None and post.get("intent") == "class"
    form = AssignmentForm(None if edit_class else post, targets=targets, profiles=options, initial=initial)
    class_form = DeviceClassForm(
        post if edit_class else None, initial={"patch_device_class": device.patch_device_class},
    ) if device else None
    review = None
    if edit_class and class_form.is_valid():
        try:
            token = post.get("review")
            review = change_device_class(
                request, device.pk, class_form.cleaned_data["patch_device_class"],
                token=token or None, confirm=post.get("confirm") == "yes",
            )
            if token:
                messages.success(request, "Device class saved.")
                return redirect(reverse("device-detail", args=[device.pk]) + "?tab=schedules")
        except ValidationError as error:
            class_form.add_error(None, " ".join(error.messages))
    elif post is not None and not edit_class and form.is_valid():
        data = form.cleaned_data
        try:
            if data["target"] not in target_labels:
                raise Http404("Assignment target is outside the current scope.")
            level, _, value = data["target"].partition(":")
            target = AssignmentTarget(level, location_id(value) if value else None, data["device_class"])
            decision = data["decision"]
            if decision == "inherit":
                decision = REMOVE_OVERRIDE
            elif decision == "disable":
                decision = None
            else:
                decision = location_id(decision)
                get_object_or_404(options, pk=decision)
            token = post.get("review")
            review = change_assignment(request, target, decision, token=token or None, confirm=post.get("confirm") == "yes")
            if token:
                messages.success(request, "Patch assignment saved.")
                if device:
                    return redirect(reverse("device-detail", args=[device.pk]) + "?tab=schedules")
                return redirect("patch-assignments")
        except ValidationError as error:
            form.add_error(None, " ".join(error.messages))
    return render(request, "devices/patch_assignments.html", {
        "form": form, "profile": profile, "device": device, "review": review, "rules": rules,
        "class_form": class_form, "edit_class": edit_class, "target_labels": target_labels,
        "preview_rows": preview_display(request, review) if review else [], "days": list(enumerate(DAYS)),
    })


def next_occurrences(configuration, now):
    if configuration.get("schema") == ADVANCED_SCHEMA:
        zone = ZoneInfo(configuration["timezone"])
        results = {}
        for window in configuration["windows"]:
            instant = next(occurrences(window, zone, now, now + timedelta(days=63)), None)
            kind = window["kind"]
            if instant is not None and (kind not in results or instant < results[kind]):
                results[kind] = instant
        return {kind: instant.astimezone(zone) for kind, instant in results.items()}
    if not configuration.get("schedules"):
        return {}
    zone = ZoneInfo(configuration["timezone"])
    today = now.astimezone(zone).date()
    results = {}
    for kind, schedule in configuration["schedules"].items():
        clock = datetime.strptime(schedule["time"], "%H:%M").time()
        for offset in range(15):
            day = today + timedelta(days=offset)
            if day.weekday() not in schedule["days"]:
                continue
            nominal = datetime.combine(day, clock)
            # The legacy agent skips nonexistent wall times and consumes one slot per local date.
            candidate = next((
                local for fold in (0, 1)
                if (local := nominal.replace(tzinfo=zone, fold=fold)).astimezone(UTC) >= now
                and local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == nominal
            ), None)
            if candidate is not None:
                results[kind] = candidate
                break
    return results


def device_schedule(device, effective, now, upcoming=None):
    return {
        "device": device, "effective": effective, "source": source_label(effective.source, device),
        "delivery": delivery_label(device, effective), "state": getattr(device, "devicepatchconfiguration", None),
        "schedules": schedule_rows(effective.configuration),
        "upcoming": next_occurrences(effective.configuration, now) if upcoming is None else upcoming,
        "last_run": getattr(device, "latest_patch_run", None),
    }


@staff_required
@require_GET
def schedules_page(request):
    query = request.GET.get("q", "").strip()[:120]
    profile = request.GET.get("profile", "")
    status = request.GET.get("status", "")
    kind = request.GET.get("kind", "")
    date_from = request.GET.get("from", "")
    date_to = request.GET.get("to", "")
    date_error = ""
    try:
        start = parse_date(date_from) if date_from else None
        end = parse_date(date_to) if date_to else None
        if (date_from and not start) or (date_to and not end) or (start and end and start > end):
            raise ValueError
    except ValueError:
        start = end = None
        date_error = "Enter a valid date range."
    devices = windows_devices(request).annotate(
        latest_patch_run_id=Subquery(ScheduledPatchRun.objects.filter(
            device=OuterRef("pk"),
        ).order_by("-finished_at", "-pk").values("pk")[:1]),
        manual_install=Subquery(PatchInstallJob.objects.filter(
            device=OuterRef("pk"), status="succeeded",
        ).order_by("-finished_at").values("finished_at")[:1]),
        scheduled_install=Subquery(ScheduledPatchRun.objects.filter(
            device=OuterRef("pk"), kind="install", status="succeeded",
        ).order_by("-finished_at").values("finished_at")[:1]),
    )
    if query:
        devices = devices.filter(hostname__icontains=query)
    devices = list(devices)
    resolver = ProfileResolver(devices)
    latest = ScheduledPatchRun.objects.in_bulk({device.latest_patch_run_id for device in devices if device.latest_patch_run_id})
    now = timezone.now()
    rows = []
    upcoming = {}
    for device in devices:
        effective = resolver.resolve(device)
        if profile and str(effective.profile_id) != profile:
            continue
        if status in ("managed", "unmanaged") and effective.managed != (status == "managed"):
            continue
        if kind in SCHEDULES and not (
            kind in effective.configuration.get("schedules", {})
            or any(window["enabled"] and window["kind"] == kind for window in effective.configuration.get("windows", []))
        ):
            continue
        device.latest_patch_run = latest.get(device.latest_patch_run_id)
        profile_key = effective.profile_id if effective.managed else None
        if profile_key not in upcoming:
            upcoming[profile_key] = next_occurrences(effective.configuration, now)
        row = device_schedule(device, effective, now, upcoming[profile_key])
        if (start or end) and not any(
            (not start or value.date() >= start) and (not end or value.date() <= end)
            for key, value in row["upcoming"].items() if kind not in SCHEDULES or key == kind
        ):
            continue
        row["last_install"] = max(filter(None, (device.manual_install, device.scheduled_install)), default=None)
        rows.append(row)
    page, filters = page_of(request, rows)
    profiles = PatchProfile.objects.filter(pk__in=visible_assignments(request).values("profile_id")).order_by("name")
    return render(request, "devices/patch_schedules.html", {
        "page": page, "filters": filters, "query": query, "selected_profile": profile, "profiles": profiles,
        "status": status, "kind": kind, "schedule_kinds": SCHEDULES.items(),
        "date_from": date_from, "date_to": date_to, "date_error": date_error,
    })
