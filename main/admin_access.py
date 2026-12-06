from secrets import compare_digest

from django.conf import settings
from django.http import HttpResponseNotFound


class PlatformAdminHostMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        admin_path = request.path_info == "/admin" or request.path_info.startswith("/admin/")
        if not settings.DEBUG and admin_path:
            host = request.get_host().partition(":")[0].lower()
            token = request.headers.get("X-VersaBill-Admin-Proxy-Token", "")
            if (
                not settings.PLATFORM_ADMIN_HOST or host != settings.PLATFORM_ADMIN_HOST
                or not settings.PLATFORM_ADMIN_PROXY_TOKEN
                or not compare_digest(token.encode(), settings.PLATFORM_ADMIN_PROXY_TOKEN.encode())
            ):
                return HttpResponseNotFound()
        return self.get_response(request)
