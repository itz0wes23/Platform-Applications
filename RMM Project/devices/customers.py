from datetime import timedelta

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .enrollment import agent_transport, enrollment_site, issue_token
from .models import Customer, Site
from .patch_profile_changes import lock_patch_changes, validate_device_patch_location
from .scope import current_scope, scoped_devices, selected_location, staff_required


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ("name",)


class SiteForm(forms.Form):
    name = forms.CharField(max_length=120, label="Site name")


class DeviceLocationForm(forms.Form):
    customer = forms.ModelChoiceField(Customer.objects.all(), required=False, empty_label="Unassigned")
    site = forms.ModelChoiceField(Site.objects.select_related("customer"), required=False, empty_label="No site")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["site"].label_from_instance = lambda site: f"{site.customer.name} / {site.name}"

    def clean(self):
        cleaned = super().clean()
        site, customer = cleaned.get("site"), cleaned.get("customer")
        if site and site.customer_id != getattr(customer, "pk", None):
            self.add_error("site", "Select a site belonging to the selected customer.")
        return cleaned


def device_counts(now, relation="", scope_filter=Q()):
    prefix = f"{relation}__" if relation else ""
    online = Q(**{f"{prefix}last_seen__gt": now - timedelta(minutes=3)})
    updates = Q(**{
        f"{prefix}patch_scan_at__gt": now - timedelta(hours=36),
        f"{prefix}patch_scan_error": "",
    }) & ~Q(**{f"{prefix}available_updates": []})
    device = f"{prefix}pk"
    return {
        "device_total": Count(device, filter=scope_filter),
        "device_online": Count(device, filter=scope_filter & online),
        "device_offline": Count(device, filter=scope_filter & ~online),
        "device_updates": Count(device, filter=scope_filter & updates),
    }


def customer_tab(pk, tab):
    return f"{reverse('customer-detail', args=[pk])}?tab={tab}"


@staff_required
@require_http_methods(["GET", "POST"])
def customer_list(request):
    scope = current_scope(request)
    if request.method == "POST" and scope.customer:
        return HttpResponseForbidden("Switch to All Customers to create a customer.")
    form = CustomerForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        return redirect("customer-detail", pk=form.save().pk)
    query = request.GET.get("q", "").strip()[:120]
    customers = scope.customers(request).filter(name__icontains=query)
    sites = Site.objects.filter(customer=OuterRef("pk"))
    if scope.site:
        sites = sites.filter(pk=scope.site.pk)
    site_totals = sites.order_by().values("customer").annotate(total=Count("pk")).values("total")
    device_filter = Q(devices__site=scope.site) if scope.site else Q()
    customers = customers.annotate(
        site_total=Coalesce(Subquery(site_totals), 0),
        **device_counts(timezone.now(), "devices", device_filter),
    )
    return render(request, "devices/customers.html", {
        "customers": customers, "form": form, "query": query,
    })


@staff_required
@require_http_methods(["GET", "POST"])
def customer_detail(request, pk):
    scope = current_scope(request)
    customer = get_object_or_404(scope.customers(request), pk=pk)
    sites = customer.sites.all()
    if scope.site:
        sites = sites.filter(pk=scope.site.pk)
    selected_site = selected_location(sites, request.GET.get("site", "")) or scope.site
    devices = scoped_devices(request, customer.devices.select_related("site"))
    now = timezone.now()
    counts = devices.aggregate(**device_counts(now))
    counts["site_total"] = sites.count()
    if selected_site:
        devices = devices.filter(site=selected_site)

    tab = request.GET.get("tab", "devices" if "site" in request.GET else "overview")
    if tab not in ("overview", "sites", "devices", "settings"):
        tab = "overview"
    customer_form = CustomerForm(instance=customer)
    site_form = SiteForm()
    edit_site = selected_location(sites, request.GET.get("edit_site", "")) if tab == "sites" else None
    if edit_site:
        site_form = SiteForm(initial={"name": edit_site.name})

    token = None
    token_site = None
    error = ""
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "edit-customer":
            tab = "settings"
            customer_form = CustomerForm(request.POST, instance=customer)
            if customer_form.is_valid():
                customer_form.save()
                return redirect(customer_tab(pk, "settings"))
        elif action in ("site", "edit-site"):
            tab = "sites"
            if action == "site" and scope.site:
                return HttpResponseForbidden("Switch to All Sites to create a site.")
            edit_site = None
            if action == "edit-site":
                edit_site = selected_location(sites, request.POST.get("site", ""))
                if edit_site is None:
                    return HttpResponseForbidden("Select a site to edit.")
            site_form = SiteForm(request.POST)
            if site_form.is_valid():
                name = site_form.cleaned_data["name"]
                try:
                    with transaction.atomic():
                        if edit_site:
                            edit_site.name = name
                            edit_site.save(update_fields=["name"])
                        else:
                            customer.sites.create(name=name)
                except IntegrityError:
                    if not customer.sites.filter(name=name).exclude(pk=getattr(edit_site, "pk", None)).exists():
                        raise
                    site_form.add_error("name", "This customer already has a site with that name.")
                else:
                    return redirect(customer_tab(pk, "sites"))
        elif action == "token":
            tab = "settings"
            if agent_transport(request):
                token_site = enrollment_site(request, customer)
                token = issue_token(customer, token_site)
            else:
                error = "Use HTTPS or the configured LAN address to issue a token."
        else:
            error = "Select a customer action."

    if tab == "sites":
        sites = sites.annotate(**device_counts(now, "devices", Q(devices__customer=customer)))
    return render(request, "devices/customer.html", {
        "customer": customer, "customer_form": customer_form, "form": site_form,
        "token": token, "token_site": token_site, "error": error, "counts": counts,
        "sites": sites, "selected_site": selected_site, "devices": devices, "edit_site": edit_site,
        "show_site_form": (not scope.site and request.GET.get("add_site") == "1") or site_form.is_bound or edit_site is not None,
        "tab": tab, "tabs": ("overview", "sites", "devices", "settings"),
        "online_cutoff": now - timedelta(minutes=3),
    }, status=400 if error else 200)


@staff_required
@require_POST
@transaction.atomic
def move_device(request, pk):
    lock_patch_changes()
    devices = scoped_devices(request)
    device = get_object_or_404(devices.select_for_update(), pk=pk)
    form = DeviceLocationForm(request.POST)
    if not form.is_valid():
        return render(request, "devices/device_location.html", {"device": device, "location_form": form}, status=400)
    customer, site = form.cleaned_data["customer"], form.cleaned_data["site"]
    try:
        validate_device_patch_location(device, customer, site)
    except ValidationError as error:
        form.add_error(None, error)
        return render(request, "devices/device_location.html", {"device": device, "location_form": form}, status=409)
    if not devices.filter(pk=pk).update(customer=customer, site=site):
        return redirect("devices")
    messages.success(request, f"Location updated for {device.hostname}.")
    return redirect("device-detail", pk=pk) if devices.filter(pk=pk).exists() else redirect("devices")
