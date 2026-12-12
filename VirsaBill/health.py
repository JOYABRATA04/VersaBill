"""Minimal process and database probes for the staging ingress."""
from django.core.cache import caches
from redis.exceptions import RedisError

from django.db import DatabaseError, connections
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe


@require_safe
@never_cache
def live(request):
    return JsonResponse({'ok': True})


@require_safe
@never_cache
def ready(request):
    try:
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({'ok': False}, status=503)
    return JsonResponse({'ok': True})

@require_safe
@never_cache
def auth_ready(request):
    """Monitor shared OTP storage separately from billing readiness."""
    from uuid import uuid4

    key = f"minty:probe:{uuid4().hex}"
    cache = caches["security"]
    try:
        available = cache.add(key, "ok", timeout=10) and cache.get(key) == "ok"
        cache.delete(key)
    except (RedisError, OSError):
        available = False
    return JsonResponse({"ok": available}, status=200 if available else 503)
