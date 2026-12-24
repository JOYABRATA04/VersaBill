from django.apps import AppConfig
from django.conf import settings
from django.core.checks import register


class MainConfig(AppConfig):
    name = 'main'

    def ready(self):
        if getattr(settings, "MAIL_WORKER", False):
            return
        from . import live  # Register post-commit workspace notifications.
        from .deployment_checks import check_payment_merchants, check_platform_admin

        register(check_payment_merchants)
        register(check_platform_admin, deploy=True)
