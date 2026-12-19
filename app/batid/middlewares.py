# middlewares.py
import ipaddress
import logging
import secrets

from batid.services.request import get_client_ip
from django.conf import settings
from django.http import HttpResponseForbidden


class SimpleRequestLoggerMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.logger = logging.getLogger("django.request")

    def __call__(self, request):
        self.logger.info(f"{request.method} {request.get_full_path()}")
        return self.get_response(request)


class BlockIPMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Get client IP
        ip = get_client_ip(request)

        if ip in getattr(settings, "BLOCKED_IPS", []):
            return HttpResponseForbidden("🚫 Access Denied: Your IP is blocked.")

        return self.get_response(request)


class SiteProxyClientIPMiddleware:
    """Trust the contributor IP sent by the RNB site relay.

    The site calls the API from its server: without this, every call made for a
    signed-in user would carry the site's IP in the call log, the throttles and
    BlockIPMiddleware. The IP is trusted only when the shared secret matches; an
    unset secret trusts nothing.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        client_ip = _site_client_ip(request)
        if client_ip is not None:
            request.META["REMOTE_ADDR"] = client_ip
            request.META["HTTP_X_FORWARDED_FOR"] = client_ip
        return self.get_response(request)


def _site_client_ip(request) -> str | None:
    expected_secret = settings.SITE_PROXY_SECRET
    sent_secret = request.META.get("HTTP_X_SITE_PROXY_SECRET")
    if not expected_secret or not sent_secret:
        return None
    if not secrets.compare_digest(sent_secret.encode(), expected_secret.encode()):
        return None
    try:
        return str(ipaddress.ip_address(request.META.get("HTTP_X_SITE_CLIENT_IP", "")))
    except ValueError:
        return None
