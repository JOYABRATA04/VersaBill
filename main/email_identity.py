from uuid import uuid4

from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError

from .models import UserMaster


def normalize_login_email(value):
    if not isinstance(value, str):
        return None

    value = value.strip()
    if len(value) > 254:
        return None

    local, separator, domain = value.rpartition("@")
    if not separator or not local.isascii():
        return None

    try:
        domain = domain.encode("idna").decode("ascii")
        email = f"{local.lower()}@{domain.lower()}"
        if len(email) > 254:
            return None
        validate_email(email)
    except (UnicodeError, ValidationError):
        return None
    return email


def get_or_create_email_user(email):
    user, _ = UserMaster.objects.get_or_create(
        login_email=email,
        defaults={
            "username": f"workspace-{uuid4().hex}",
            "email": email,
            "password": make_password(None),
        },
    )
    if user.login_email != email:
        raise IntegrityError("The login address conflicts with an existing account.")
    return user
