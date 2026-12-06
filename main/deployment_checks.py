import re

from django.conf import settings
from django.core.checks import Error


def check_payment_merchants(app_configs, **kwargs):
    merchants = settings.PAYMENT_MERCHANTS
    if not isinstance(merchants, dict):
        return [Error("VERSABILL_PAYMENT_MERCHANTS must be a JSON object.", id="main.E001")]

    errors, assigned_methods = [], set()
    for code, config in merchants.items():
        if (
            not isinstance(code, str) or not re.fullmatch("[a-z0-9_-]{1,80}", code)
            or not isinstance(config, dict)
            or not isinstance(config.get("secret"), str) or len(config["secret"]) < 32
            or type(config.get("organisation")) is not int or config["organisation"] <= 0
            or not isinstance(config.get("payment_types"), list) or not config["payment_types"]
            or any(type(pk) is not int or pk <= 0 for pk in config["payment_types"])
        ):
            errors.append(Error("A payment merchant binding is malformed.", id="main.E002"))
            continue
        methods = {(config["organisation"], pk) for pk in config["payment_types"]}
        if assigned_methods.intersection(methods):
            errors.append(Error("A payment method belongs to multiple merchant bindings.", id="main.E003"))
        assigned_methods.update(methods)
    return errors


def check_platform_admin(app_configs, **kwargs):
    if settings.PLATFORM_ADMIN_HOST and (
        settings.PLATFORM_ADMIN_HOST not in settings.ALLOWED_HOSTS
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", settings.PLATFORM_ADMIN_HOST)
        or len(settings.PLATFORM_ADMIN_PROXY_TOKEN) < 32
    ):
        return [Error("The platform admin requires an explicit allowed host and a proxy token of at least 32 characters.", id="main.E004")]
    return []
