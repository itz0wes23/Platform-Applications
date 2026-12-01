from dataclasses import dataclass

from django.contrib.auth.decorators import user_passes_test
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache

from .models import Customer, Device, Site


SESSION_KEY = "rmm_scope"


def is_platform_staff(user):
    return user.is_active and user.is_staff


def staff_required(view):
    return never_cache(user_passes_test(is_platform_staff, login_url="login")(view))


def authorized_customers(request):
    return Customer.objects.all() if is_platform_staff(request.user) else Customer.objects.none()


def location_id(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise Http404("Invalid location.")
    pk = int(value)
    if not 0 < pk <= 2**63 - 1:
        raise Http404("Invalid location.")
    return pk


def selected_location(locations, value):
    return get_object_or_404(locations, pk=location_id(value)) if value else None


@dataclass(frozen=True)
class Scope:
    customer: Customer | None = None
    site: Site | None = None

    def devices(self, request, queryset=None):
        if queryset is None:
            queryset = Device.objects.all()
        if not is_platform_staff(request.user):
            return queryset.none()
        if self.customer:
            queryset = queryset.filter(customer_id=self.customer.pk)
        if self.site:
            queryset = queryset.filter(site_id=self.site.pk)
        return queryset

    def customers(self, request):
        customers = authorized_customers(request)
        return customers.filter(pk=self.customer.pk) if self.customer else customers


def resolve_scope(request, customer_value, site_value):
    customer = selected_location(authorized_customers(request), customer_value)
    sites = customer.sites.all() if customer else Site.objects.none()
    return Scope(customer, selected_location(sites, site_value))


def current_scope(request):
    if not hasattr(request, "rmm_scope"):
        customer_id, site_id = request.session.get(SESSION_KEY, (None, None))
        customer = authorized_customers(request).filter(pk=customer_id).first() if customer_id else None
        site = customer.sites.filter(pk=site_id).first() if customer and site_id else None
        if customer_id and not customer:
            request.session.pop(SESSION_KEY)
        elif site_id and not site:
            request.session[SESSION_KEY] = [customer_id, None]
        request.rmm_scope = Scope(customer, site)
    return request.rmm_scope


def scoped_devices(request, queryset=None):
    return current_scope(request).devices(request, queryset)
