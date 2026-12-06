"""Minimal process and database probes for the staging ingress."""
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
