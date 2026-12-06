from django.apps import AppConfig
from django.core.checks import register


class MainConfig(AppConfig):
    name = 'main'

    def ready(self):
        from .deployment_checks import check_payment_merchants, check_platform_admin

        register(check_payment_merchants)
        register(check_platform_admin, deploy=True)
