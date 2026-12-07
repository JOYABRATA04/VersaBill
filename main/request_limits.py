import hashlib
from ipaddress import ip_address

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone


def client_ip(request):
    """
    Read the address set by an explicitly configured, sanitizing proxy.
    """

    remote = request.META.get("REMOTE_ADDR", "unknown")
    if remote in settings.TRUSTED_CLIENT_IP_PROXIES:
        try:
            return str(ip_address(request.headers.get("X-Real-IP", "")))
        except ValueError:
            return remote
    return remote


def hash_key(value):
    return hashlib.sha256(
        str(value).encode("utf-8")
    ).hexdigest()


def rate_limit(key, limit, period):
    """Return True when the rate limit has been exceeded."""
    key = f"{key}:{int(timezone.now().timestamp()) // period}"
    cache.add(key, 0, timeout=2 * period)

    try:
        count = cache.incr(key)
    except ValueError:
        return True

    return count > limit
