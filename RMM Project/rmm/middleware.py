from django.conf import settings
from django.http.request import split_domain_port


class DirectLanCookies:
    """Allow host-only auth cookies over HTTP on the explicitly enabled LAN IP."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not settings.RMM_HTTP_LAN_IP:
            return self.get_response(request)

        host, _ = split_domain_port(request.get_host())
        if host != settings.RMM_HTTP_LAN_IP:
            return self.get_response(request)

        # The direct listener accepts client traffic, including client-supplied headers.
        request.META.pop("HTTP_X_FORWARDED_PROTO", None)
        response = self.get_response(request)
        if not request.is_secure():
            for name in (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME):
                if name in response.cookies:
                    response.cookies[name]["secure"] = ""
        return response
