import hashlib
from functools import wraps
from ipaddress import ip_address

from django.conf import settings
from django.core.cache import caches
from django.http import JsonResponse
from django.utils import timezone
from django.utils.connection import ConnectionProxy
from redis.exceptions import RedisError


security_cache = ConnectionProxy(caches, "security")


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
    security_cache.add(key, 0, timeout=2 * period)

    try:
        count = security_cache.incr(key)
    except ValueError:
        return True

    return count > limit


def require_security_cache(view):
    """Keep auth fail-closed when OTP or rate-limiting storage is unreachable."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except (RedisError, OSError):
            response = JsonResponse(
                {"ok": False, "error": "Sign-in is temporarily unavailable. Please try again."},
                status=503,
            )
            response["Retry-After"] = "5"
            response["Cache-Control"] = "no-store"
            return response

    return wrapped
