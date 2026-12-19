import base64
import hashlib
import io
import json
import re
import secrets
import time
import uuid

import pyotp
import qrcode
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .access_control import has_recent_verification, is_recent, workspace_required
from .audit import record_audit
from .auth import _consume_email_code, _issue_email_code, _rate_limit
from .crypto import decrypt_secret, encrypt_secret
from .email_identity import normalize_login_email
from .models import AuthenticatorDevice, UserMaster
from .request_limits import require_security_cache


def _response(status=200, **data):
    return JsonResponse({"ok": status == 200, **data}, status=status)


def _scope(request, version):
    return [
        request.workspace_membership.pk,
        str(version),
        request.session.get("otp_verified_at"),
    ]


def _counter(secret, code, last_counter):
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    totp = pyotp.TOTP(secret)
    current = int(time.time()) // totp.interval
    for counter in (current, current - 1, current + 1):
        if counter > last_counter and secrets.compare_digest(totp.generate_otp(counter), code):
            return counter
    return None


def _recovery_digest(code):
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _grant(request, device):
    request.session["authenticator_scope"] = _scope(request, device.version)
    request.session["authenticator_verified_at"] = timezone.now().timestamp()


def _setup_allowed(request, version):
    if not is_recent(request.session.get("otp_verified_at")):
        return _response(
            403, code="email_required", error="Verify your email to set up or replace your authenticator.",
        )
    if version and not has_recent_verification(request, version):
        return _response(403, code="authenticator_required", error="Verify your current authenticator first.")
    return None


def _prepare(request, version):
    denied = _setup_allowed(request, version)
    if denied is not None:
        return denied
    scope = _scope(request, version)
    pending = request.session.get("authenticator_setup", {})
    if pending.get("scope") == scope and 0 <= time.time() - pending["created"] <= 300:
        secret = decrypt_secret(pending["secret"])
    else:
        secret = pyotp.random_base32()
        pending = {"scope": scope, "secret": encrypt_secret(secret), "created": time.time()}
        request.session["authenticator_setup"] = pending
    uri = pyotp.TOTP(secret).provisioning_uri(name=str(request.user), issuer_name="Minty")
    buffer = io.BytesIO()
    qrcode.make(uri).save(buffer, format="PNG")
    qr = base64.b64encode(buffer.getvalue()).decode("ascii")
    return _response(mode="setup", secret=secret, qr=f"data:image/png;base64,{qr}")


@transaction.atomic
def _confirm(request, code):
    # Lock the account even before it has a device, so concurrent enrolments
    # and authenticator changes use the same serialization point.
    UserMaster.objects.select_for_update().get(pk=request.user.pk)
    device = AuthenticatorDevice.objects.filter(user=request.user).first()
    version = device.version if device else None
    denied = _setup_allowed(request, version)
    if denied is not None:
        return denied
    pending = request.session.get("authenticator_setup", {})
    if pending.get("scope") != _scope(request, version) or not 0 <= time.time() - pending["created"] <= 300:
        return _response(409, code="setup_expired", error="Setup expired. Start again to get a new QR code.")

    counter = _counter(decrypt_secret(pending["secret"]), code, -1)
    if counter is None:
        return _response(400, error="Enter the current six-digit code from the new authenticator.")
    raw_codes = [secrets.token_hex(10) for _ in range(8)]
    device, created = AuthenticatorDevice.objects.update_or_create(
        user=request.user,
        defaults={
            "secret_encrypted": pending["secret"],
            "version": uuid.uuid4(),
            "last_counter": counter,
            "recovery_hashes": [_recovery_digest(raw) for raw in raw_codes],
        },
    )
    request.session.pop("authenticator_setup", None)
    _grant(request, device)
    event = "authenticator.enrolled" if created else "authenticator.replaced"
    record_audit(event, request.workspace_organisation.pk, request.user.pk, device.pk)
    return _response(
        recovery_codes=["-".join(raw[i:i + 4] for i in range(0, len(raw), 4)) for raw in raw_codes],
    )


@transaction.atomic
def _verify(request, code):
    UserMaster.objects.select_for_update().get(pk=request.user.pk)
    device = AuthenticatorDevice.objects.filter(user=request.user).first()
    if device is None:
        return _response(409, error="Set up an authenticator first.")

    recovery_code = code.lower().replace("-", "")
    if re.fullmatch(r"[a-f0-9]{20}", recovery_code):
        digest = _recovery_digest(recovery_code)
        if digest not in device.recovery_hashes:
            return _response(400, error="That recovery code is incorrect or has already been used.")
        device.recovery_hashes.remove(digest)
        device.save(update_fields=["recovery_hashes"])
        record_audit("authenticator.recovery_used", request.workspace_organisation.pk, request.user.pk, device.pk)
    else:
        counter = _counter(decrypt_secret(device.secret_encrypted), code, device.last_counter)
        if counter is None:
            return _response(400, error="That code is incorrect or has already been used. Try the next code.")
        device.last_counter = counter
        device.save(update_fields=["last_counter"])
    _grant(request, device)
    return _response()


def _email_challenge(request, version):
    challenge = request.session.get("workspace_email_challenge")
    if (challenge and challenge.get("scope") == [request.user.pk, *_scope(request, version)]
            and challenge.get("email") == request.user.login_email
            and challenge.get("expires_at", 0) > timezone.now().timestamp()):
        return challenge
    return None


def _status(request, version):
    email_recent = is_recent(request.session.get("otp_verified_at"))
    verified = has_recent_verification(request, version)
    return _response(
        enrolled=version is not None,
        verified=verified,
        email_recent=email_recent,
        email_pending=_email_challenge(request, version) is not None,
        can_replace=bool(version and email_recent and verified),
    )


def _workspace_email(request, version, action, code):
    user = request.user
    email = normalize_login_email(user.login_email)
    if not email or email != user.login_email or user.is_staff or user.is_superuser:
        return _response(403, error="This account has no eligible workspace sign-in email.")
    if action == "send_email":
        return _issue_email_code(request, email, scope=[user.pk, *_scope(request, version)])

    challenge = _email_challenge(request, version)
    if not challenge:
        return _response(409, code="email_required", error="Request a new code for this workspace.")
    error = _consume_email_code(challenge, code)
    if error is not None:
        return error

    # Rotate on elevation. A new email check never verifies an enrolled device.
    request.session.pop("workspace_email_challenge", None)
    request.session.pop("authenticator_setup", None)
    request.session.pop("authenticator_scope", None)
    request.session.pop("authenticator_verified_at", None)
    request.session.cycle_key()
    request.session["otp_verified_at"] = timezone.now().timestamp()
    return _status(request, version)


@never_cache
@workspace_required(require_outlet=False, api=True)
@require_POST
@require_security_cache
def authenticator(request):
    try:
        if len(request.body) > 1024:
            return _response(400, error="Invalid verification request.")
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        return _response(400, error="Invalid verification request.")
    if not isinstance(data, dict):
        return _response(400, error="Invalid verification request.")

    action = data.get("action")
    if action in ("status", "prepare", "send_email", "verify_email"):
        version = AuthenticatorDevice.objects.filter(user=request.user).values_list("version", flat=True).first()
        if action in ("send_email", "verify_email"):
            return _workspace_email(request, version, action, data.get("code"))
        if action == "status":
            return _status(request, version)
        if _rate_limit(f"versabill:authenticator:prepare:{request.user.pk}", 10, 300):
            return _response(429, error="Too many setup requests. Try again in a few minutes.")
        return _prepare(request, version)

    code = data.get("code")
    if action not in ("verify", "confirm") or not isinstance(code, str) or len(code) > 32:
        return _response(400, error="Invalid verification request.")
    if _rate_limit(f"versabill:authenticator:attempt:{request.user.pk}", 5, 300):
        return _response(429, error="Too many attempts. Try again in a few minutes.")
    if action == "confirm":
        return _confirm(request, code.strip())
    return _verify(request, code.strip())
