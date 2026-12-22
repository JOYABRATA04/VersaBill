from uuid import uuid4

from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError

from .models import OrganisationMaster, OrganisationMembershipMaster, PlatformSettingMaster, UserMaster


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


def organisation_email_in_use(email, organisation_id=None):
    """Count archived organisations and inactive owners, never staff invitations."""
    contacts = OrganisationMaster.objects.filter(email__iexact=email)
    owners = OrganisationMembershipMaster.objects.filter(role__code="owner", user__login_email__iexact=email)
    if organisation_id is not None:
        contacts = contacts.exclude(pk=organisation_id)
        owners = owners.exclude(organisation_id=organisation_id)
    return contacts.exists() or owners.exists()


def check_organisation_email(email, organisation_id=None):
    # The optional contact address may have no UserMaster row to lock. Use
    # the singleton only for new address claims, inside the caller's write
    # transaction. Ordinary sign-ins, profile reads and POS never take it.
    PlatformSettingMaster.objects.select_for_update().only("pk").get_or_create(pk=1)
    if organisation_email_in_use(email, organisation_id):
        raise ValidationError("This email is already associated with another organisation.")
