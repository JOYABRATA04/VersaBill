import logging
import json
import re
import secrets
from datetime import timedelta

from django.contrib.auth import login, logout
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.mail import mailers
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.db.models import F
from .email_identity import (
    check_organisation_email, get_or_create_email_user, normalize_login_email, organisation_email_in_use,
)
from .payment_types import create_default_payment_types
from .request_limits import client_ip as _client_ip
from .request_limits import hash_key as _hash_key
from .request_limits import rate_limit as _rate_limit
from .request_limits import require_security_cache, security_cache as cache
from .transactional_email import transactional_email
from .timing import measure_billing_stage

from .models import (
    UserMaster,
    OrganisationMaster,
    OutletMaster,
    RoleMaster,
    RolePermissionMaster,
    PermissionMaster,
    OrganisationMembershipMaster,
    UserOutletAssignmentMaster,
    PlatformSettingMaster,
    SubscriptionMaster,
)

logger = logging.getLogger(__name__)

OTP_SESSION_SECONDS = 5 * 60
OTP_MAX_ATTEMPTS = 5
OTP_EMAIL_COOLDOWN = 60
OTP_MAX_REQUESTS_PER_IP = 40
OTP_MAX_REQUESTS_PER_HOUR = 10


# ---------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------

def _json_body(request):
    """Safely parse a JSON request body."""

    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}

    return data if isinstance(data, dict) else {}


def _json_error(message, status=400):
    return JsonResponse(
        {
            "ok": False,
            "error": message,
        },
        status=status,
    )


def _clear_otp_session(request):
    """Remove all pending OTP information from the session."""

    request.session.pop("email_otp_challenge", None)


def _otp_digest(challenge_id, code):
    return salted_hmac("versabill.email-otp", f"{challenge_id}:{code}", algorithm="sha256").hexdigest()


def _finish_login(request, user, membership):
    """Complete login and bind the session to a validated membership."""

    if (
        not user.is_active
        or not membership.is_active
        or not membership.organisation.is_active
        or membership.user_id != user.pk
        or membership.role.organisation_id != membership.organisation_id
    ):
        raise ValueError("Invalid organisation membership.")

    previous_key = request.session.session_key
    login(
        request,
        user,
        backend="django.contrib.auth.backends.ModelBackend",
    )

    # Django rotates the anonymous session on login. Cover unusual prior
    # session states without paying for a second rotation on normal sign-in.
    if request.session.session_key == previous_key:
        request.session.cycle_key()

    verified_at = timezone.now()
    request.session.set_expiry(
        verified_at + timedelta(days=settings.WORKSPACE_SESSION_DAYS)
    )
    request.session["otp_verified_at"] = verified_at.timestamp()

    request.session["active_membership_id"] = membership.pk
    request.session["active_organisation_id"] = membership.organisation_id

    request.session.pop("active_outlet_id", None)
    request.session.pop("workspace_scope_organisation_id", None)


def _get_active_membership(request):
    """Retrieve the authenticated user's current valid membership."""

    membership_id = request.session.get("active_membership_id")

    if not membership_id:
        return None

    return (
        OrganisationMembershipMaster.objects.filter(
            pk=membership_id,
            user=request.user,
            is_active=True,
            organisation__is_active=True,
            role__organisation_id=F("organisation_id"),
        )
        .select_related("organisation", "role", "user")
        .first()
    )


def _get_allowed_outlets(membership):
    """Return only active outlets belonging to this membership's organisation."""
    from .access_control import get_allowed_outlets
    return get_allowed_outlets(membership)


# ---------------------------------------------------------
# AUTH PAGE
# ---------------------------------------------------------

@ensure_csrf_cookie
def auth_page(request):
    if request.user.is_authenticated:
        return redirect("main:dashboard")

    return render(request, "main/auth.html")


# ---------------------------------------------------------
# REQUEST OTP
# ---------------------------------------------------------

@require_POST
@require_security_cache
def request_otp(request):
    if request.user.is_authenticated:
        return _json_error("You are already signed in.", 409)

    data = _json_body(request)
    mode = data.get("mode", "admin")
    email = normalize_login_email(data.get("email"))
    raw_org_id = data.get("org_id", "")

    if mode not in ("admin", "staff"):
        return _json_error("Invalid sign-in mode.")
    if not email:
        return _json_error("Enter a valid email address.")
    if data.get("consent") is not True:
        return _json_error("Please accept the Terms and acknowledge the Privacy Policy.")
    if not isinstance(raw_org_id, str):
        return _json_error("Invalid Organisation ID.")

    organisation_id = raw_org_id.strip().upper() if mode == "staff" else ""
    if mode == "staff" and not re.fullmatch(r"[A-Z0-9-]{1,64}", organisation_id):
        return _json_error("Enter a valid Organisation ID.")

    if mode == "admin":
        # Throttle before the lookup so it cannot be used to probe addresses freely.
        if _rate_limit(f"versabill:email-precheck:ip:{_hash_key(_client_ip(request))}", OTP_MAX_REQUESTS_PER_IP, 5 * 60):
            return _json_error("Too many OTP requests. Please wait and try again.", 429)
        error = _owner_tab_error(email)
        if error is not None:
            return error

    return _issue_email_code(request, email, mode=mode, organisation_id=organisation_id)


def _owner_tab_error(email):
    """Reject addresses the admin tab can never sign in, before any email is sent."""
    user = UserMaster.objects.filter(login_email=email).first()
    if user:
        if not user.is_active or user.is_staff or user.is_superuser:
            return _json_error("This account is unavailable for workspace sign-in.", 403)
        if user.organisation_memberships.exists():
            if user.organisation_memberships.filter(
                is_active=True, organisation__is_active=True,
                role__code__in=["owner", "admin", "manager"],
                role__organisation_id=F("organisation_id"),
            ).exists():
                return None
            return _json_error("Sign in using the Staff tab and your Organisation ID.", 403)
    if organisation_email_in_use(email):
        return _json_error("This email is already linked to an organisation. Contact Minty support for access.", 409)
    return None


def _issue_email_code(request, email, *, mode=None, organisation_id="", scope=None):
    """Share delivery and throttle budgets, keeping workspace and login challenges separate."""
    workspace = scope is not None
    session_key = "workspace_email_challenge" if workspace else "email_otp_challenge"
    destination = "in the Minty verification dialog" if workspace else "on the Minty sign-in page"
    email_hash = _hash_key(email)
    cooldown_key = f"versabill:email-otp:cooldown:{email_hash}"
    ip_limit_key = f"versabill:email-otp:ip:{_hash_key(_client_ip(request))}"
    hourly_key = f"versabill:email-otp:hourly:{email_hash}"

    if _rate_limit(ip_limit_key, OTP_MAX_REQUESTS_PER_IP, 5 * 60):
        return _json_error("Too many OTP requests. Please wait and try again.", 429)
    if not cache.add(cooldown_key, True, timeout=OTP_EMAIL_COOLDOWN):
        return _json_error("Please wait before requesting another OTP.", 429)
    if _rate_limit(hourly_key, OTP_MAX_REQUESTS_PER_HOUR, 60 * 60) or _rate_limit(
        "versabill:email-otp:global", settings.EMAIL_OTP_HOURLY_LIMIT, 60 * 60,
    ):
        return _json_error("OTP request limit reached. Please try again later.", 429)

    challenge_id = secrets.token_urlsafe(24)
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge_key = f"versabill:email-otp:challenge:{challenge_id}"

    try:
        # Staff and admin requests use the same delivery path. Access checks
        # run after the user has demonstrated control of the mailbox.
        message = transactional_email(
            subject="Your Minty verification code" if workspace else "Your Minty sign-in code",
            heading="Verify your identity" if workspace else "Verify your sign-in",
            kind="workspace_otp" if workspace else "otp",
            body=(
                f"This code expires in {OTP_SESSION_SECONDS // 60} minutes and can be used once. "
                f"Keep it private and enter it only {destination}.\n\n"
                "If you didn’t request a code, you can ignore this email."
            ),
            otp_code=code,
            recipient=email,
        )
        with measure_billing_stage(request, "otp_provider"):
            sent = mailers.default.send_messages([message])
    except Exception as exc:
        logger.warning("Email OTP delivery failed error_type=%s", type(exc).__name__)
        sent = 0

    if sent != 1:
        cache.delete(cooldown_key)
        return _json_error("We could not send the email. Please try again later.", 502)

    cache.set(challenge_key, _otp_digest(challenge_id, code), timeout=OTP_SESSION_SECONDS)
    previous_challenge = request.session.get(session_key)
    if previous_challenge:
        previous_key = f"versabill:email-otp:challenge:{previous_challenge['id']}"
        cache.add(f"{previous_key}:closed", True, timeout=OTP_SESSION_SECONDS)
        cache.delete(previous_key)

    if not workspace:
        request.session.pop("pending_admin_email", None)
        request.session.pop("pending_admin_expires_at", None)
    request.session[session_key] = {
        "scope": scope,
        "id": challenge_id,
        "email": email,
        "mode": mode,
        "organisation_id": organisation_id,
        "expires_at": timezone.now().timestamp() + OTP_SESSION_SECONDS,
    }

    local, domain = email.rsplit("@", 1)
    return JsonResponse({
        "ok": True,
        "message": "Verification code sent.",
        "masked_email": f"{local[0]}•••@{domain}",
        "resend_after": OTP_EMAIL_COOLDOWN,
    })


def _consume_email_code(challenge, code):
    """Return an error response, or None after atomic single-use consumption."""
    expired_message = "Your verification session has expired. Request a new OTP."
    if not challenge or timezone.now().timestamp() >= challenge["expires_at"]:
        return _json_error(expired_message)

    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code.strip()):
        return _json_error("Enter the complete 6-digit verification code.")

    challenge_id = challenge["id"]
    challenge_key = f"versabill:email-otp:challenge:{challenge_id}"
    closed_key = f"{challenge_key}:closed"
    challenge_state = cache.get_many([challenge_key, closed_key])
    expected_digest = challenge_state.get(challenge_key)
    if not expected_digest or challenge_state.get(closed_key):
        return _json_error(expired_message)

    # Reserve attempts and consume a correct code atomically in the shared
    # production cache so parallel requests cannot reuse the same code.
    attempt = next((
        number for number in range(1, OTP_MAX_ATTEMPTS + 1)
        if cache.add(f"{challenge_key}:attempt:{number}", True, timeout=OTP_SESSION_SECONDS)
    ), None)
    limit_message = "Too many incorrect attempts. Request a new OTP."
    if attempt is None:
        return _json_error(limit_message, 429)
    if not constant_time_compare(expected_digest, _otp_digest(challenge_id, code.strip())):
        if attempt == OTP_MAX_ATTEMPTS:
            return _json_error(limit_message, 429)
        return _json_error("The verification code is incorrect or expired.")

    if timezone.now().timestamp() >= challenge["expires_at"] or not cache.add(
        closed_key, True, timeout=OTP_SESSION_SECONDS,
    ):
        return _json_error(expired_message)

    cache.delete(challenge_key)
    return None


# ---------------------------------------------------------
# VERIFY OTP
# ---------------------------------------------------------

@never_cache
@require_POST
@require_security_cache
def verify_otp(request):
    if request.user.is_authenticated:
        return _json_error("You are already signed in.", 409)

    challenge = request.session.get("email_otp_challenge")
    expired_message = "Your verification session has expired. Request a new OTP."
    if not challenge or timezone.now().timestamp() >= challenge["expires_at"]:
        _clear_otp_session(request)
        return _json_error(expired_message)

    error = _consume_email_code(challenge, _json_body(request).get("code", ""))
    if error is not None:
        return error
    _clear_otp_session(request)

    email = challenge["email"]
    mode = challenge["mode"]
    organisation_id = challenge["organisation_id"]
    user = UserMaster.objects.filter(login_email=email).first()
    if user and (user.login_email != email or not user.is_active or user.is_staff or user.is_superuser):
        return _json_error("This account is unavailable for workspace sign-in.", 403)

    # -----------------------------------------------------
    # STAFF SIGN-IN
    # -----------------------------------------------------

    if mode == "staff":
        with transaction.atomic():
            if not user or not UserMaster.objects.select_for_update().filter(
                pk=user.pk, login_email=email, is_active=True, is_staff=False, is_superuser=False,
            ).exists():
                return _json_error("This account does not have access to that organisation.", 403)
            membership = (
                OrganisationMembershipMaster.objects.select_for_update().filter(
                    organisation__organisation_id=organisation_id,
                    organisation__is_active=True,
                    user_id=user.pk,
                    role__organisation_id=F("organisation_id"),
                )
                .first()
            )
            if not membership or (not membership.is_active and (
                not membership.invitation_expires_at
                or membership.invitation_expires_at <= timezone.now()
            )):
                return _json_error("This account does not have access to that organisation.", 403)

            if not UserOutletAssignmentMaster.objects.filter(
                membership=membership, is_active=True, outlet__is_active=True,
                outlet__organisation_id=membership.organisation_id,
            ).exists():
                return _json_error("No active outlet has been assigned to this account.", 403)

            if not membership.is_active:
                membership.is_active = True
                membership.invitation_expires_at = None
                membership.save(update_fields=["is_active", "invitation_expires_at"])

        _finish_login(request, membership.user, membership)

        return JsonResponse({
            "ok": True,
            "redirect_url": reverse("main:dashboard"),
            "onboarding_required": False,
        })

    # -----------------------------------------------------
    # ADMIN SIGN-IN
    # -----------------------------------------------------

    if user:
        admin_membership = (
            OrganisationMembershipMaster.objects.filter(
                user=user,
                is_active=True,
                organisation__is_active=True,
                role__code__in=["owner", "admin", "manager"],
                role__organisation_id=F("organisation_id"),
            )
            .select_related("organisation", "role")
            .order_by("-joined_at", "-pk")
            .first()
        )

        if admin_membership:
            _finish_login(request, user, admin_membership)

            return JsonResponse({
                "ok": True,
                "redirect_url": reverse("main:dashboard"),
                "onboarding_required": False,
            })

        if user.organisation_memberships.exists():
            return _json_error(
                "Sign in using the Staff tab and your Organisation ID.",
                403,
            )

    if organisation_email_in_use(email):
        return _json_error("This email is already linked to an organisation. Contact Minty support for access.", 409)

    request.session.cycle_key()
    request.session["pending_admin_email"] = email
    request.session["pending_admin_expires_at"] = (
        timezone.now() + timedelta(minutes=10)
    ).timestamp()

    return JsonResponse({
        "ok": True,
        "onboarding_required": True,
    })


# ---------------------------------------------------------
# DEFAULT ORGANISATION ROLES
# ---------------------------------------------------------

def _create_default_roles(organisation):
    """Create the initial Owner, Admin and Staff roles."""

    permission_definitions = [
        ("dashboard.view", "View dashboard", "Dashboard"),
        ("pos.use", "Use POS", "POS"),
        ("orders.view", "View orders", "Orders"),
        ("orders.manage", "Manage orders", "Orders"),
        ("finance.view", "View invoices and payments", "Finance"),
        ("products.view", "View products", "Products"),
        ("products.manage", "Manage products", "Products"),
        ("customers.view", "View customers", "Customers"),
        ("customers.manage", "Manage customers", "Customers"),
        ("reports.view", "View reports", "Reports"),
        ("staff.manage", "Manage staff", "Administration"),
        ("settings.manage", "Manage settings", "Settings"),
        ("outlets.switch", "Switch between outlets", "Administration"),
        ("inventory.view", "View inventory", "Inventory"),
        ("inventory.manage", "Manage inventory", "Inventory"),
    ]

    permissions = PermissionMaster.objects.in_bulk(
        [code for code, _, _ in permission_definitions], field_name="code",
    )
    # Only bootstrap missing global permissions. Existing platform customisation
    # and the unique code constraint govern simultaneous first-time setup.
    for code, name, module in permission_definitions:
        if code not in permissions:
            permissions[code], _ = PermissionMaster.objects.get_or_create(
                code=code, defaults={"name": name, "module": module},
            )

    RoleMaster.objects.bulk_create([
        RoleMaster(organisation=organisation, name=name, code=code, is_system=True)
        for code, name in (("owner", "Owner"), ("admin", "Admin"), ("staff", "Staff"))
    ])
    # Re-read IDs because MySQL does not populate them on bulk insert.
    roles = {role.code: role for role in RoleMaster.objects.filter(organisation=organisation)}

    # Admin: operational management, but not platform ownership.
    admin_permissions = [
        "dashboard.view",
        "pos.use",
        "orders.view",
        "orders.manage",
        "finance.view",
        "products.view",
        "products.manage",
        "customers.view",
        "customers.manage",
        "reports.view",
        "staff.manage",
        "outlets.switch",
        "inventory.view",
        "inventory.manage",
    ]

    # Staff: basic operational access.
    staff_permissions = [
        "dashboard.view",
        "pos.use",
        "orders.view",
        "products.view",
    ]

    RolePermissionMaster.objects.bulk_create([
        RolePermissionMaster(role=roles[role_code], permission=permissions[permission_code])
        for role_code, permission_codes in (
            ("owner", permissions), ("admin", admin_permissions), ("staff", staff_permissions),
        )
        for permission_code in permission_codes
    ])

    return roles["owner"], roles["admin"], roles["staff"]


# ---------------------------------------------------------
# COMPLETE ORGANISATION SETUP
# ---------------------------------------------------------

@never_cache
@require_POST
def complete_organisation_setup(request):
    if request.user.is_authenticated:
        return _json_error("You are already signed in.", 409)

    email = normalize_login_email(request.session.get("pending_admin_email"))
    expires_at = request.session.get("pending_admin_expires_at")

    if not email or not expires_at:
        return _json_error(
            "Your setup session has expired. Please sign in again."
        )

    try:
        if timezone.now().timestamp() >= float(expires_at):
            request.session.pop("pending_admin_email", None)
            request.session.pop("pending_admin_expires_at", None)

            return _json_error(
                "Your setup session has expired. Please sign in again."
            )
    except (TypeError, ValueError):
        request.session.pop("pending_admin_email", None)
        request.session.pop("pending_admin_expires_at", None)

        return _json_error(
            "Your setup session is invalid. Please sign in again."
        )

    data = _json_body(request)

    organisation_name = data.get("org_name", "")
    mobile = data.get("mobile_number", "")
    outlet_name = data.get("outlet_name", "")

    if not all(
        isinstance(value, str)
        for value in (
            organisation_name,
            mobile,
            outlet_name,
        )
    ):
        return _json_error("Invalid organisation details.")

    organisation_name = organisation_name.strip()
    mobile = re.fullmatch(r"(?:\+?91)?([6-9][0-9]{9})", re.sub(r"[\s-]", "", mobile))
    outlet_name = outlet_name.strip() or "Main Outlet"

    if not organisation_name:
        return _json_error("Organisation name is required.")

    if len(organisation_name) > 180:
        return _json_error("Organisation name is too long.")

    if len(outlet_name) > 150:
        return _json_error("Outlet name is too long.")

    if not mobile:
        return _json_error("Enter a valid 10-digit mobile number.")

    try:
        with transaction.atomic():
            user = get_or_create_email_user(email)
            user = UserMaster.objects.select_for_update().get(pk=user.pk)

            if not user.is_active or user.is_staff or user.is_superuser:
                return _json_error("This account is unavailable for workspace sign-in.", 403)

            if user.organisation_memberships.exists():
                return _json_error(
                    "This account already belongs to an organisation. Please sign in again.",
                    409,
                )

            platform_settings = PlatformSettingMaster.get_settings()
            organisation = OrganisationMaster.objects.create(
                name=organisation_name,
                business_category=OrganisationMaster.DEFAULT_BUSINESS_CATEGORY,
                email=email,
                phone_number=mobile.group(1),
                pending_welcome_email=email if platform_settings.welcome_email_enabled else "",
            )

            # Create default payment types for the organisation.
            create_default_payment_types(organisation, new_organisation=True)

            outlet = OutletMaster.objects.create(
                organisation=organisation,
                name=outlet_name,
            )

            owner_role, _, _ = _create_default_roles(organisation)

            membership = OrganisationMembershipMaster.objects.create(
                organisation=organisation,
                user=user,
                role=owner_role,
            )

            trial_days = platform_settings.trial_days or OrganisationMaster.SIGNUP_TRIAL_DAYS

            starts_at = timezone.now()

            SubscriptionMaster.objects.create(
                organisation=organisation,
                status=SubscriptionMaster.STATUS_TRIAL,
                starts_at=starts_at,
                ends_at=starts_at + timedelta(days=trial_days),
            )
            # Take the shared address lock only at commit, after provisioning.
            # A conflicting admin change rolls back the entire new workspace.
            try:
                check_organisation_email(email, organisation.pk)
            except ValidationError:
                transaction.set_rollback(True)
                return _json_error(
                    "This email is already linked to an organisation. Contact Minty support for access.", 409,
                )

    except IntegrityError:
        return _json_error(
            "The organisation could not be created because of a "
            "conflicting record. Please try again."
        )

    except Exception:
        logger.exception("Organisation setup failed")
        return _json_error(
            "An unexpected error occurred during organisation setup.",
            500,
        )

    request.session.pop("pending_admin_email", None)
    request.session.pop("pending_admin_expires_at", None)

    _finish_login(request, user, membership)

    return JsonResponse({
        "ok": True,
        "redirect_url": reverse("main:dashboard"),
        "organisation_id": organisation.organisation_id,
        "organisation_name": organisation.name,
        "outlet_name": outlet.name,
        "trial_days": trial_days,
    })


# ---------------------------------------------------------
# DASHBOARD
# ---------------------------------------------------------

@login_required
def dashboard(request):
    membership = _get_active_membership(request)

    if not membership:
        logout(request)
        return redirect("main:auth")

    outlets = _get_allowed_outlets(membership)

    selected_outlet_id = request.session.get("active_outlet_id")

    selected_outlet = outlets.filter(
        pk=selected_outlet_id
    ).first()

    if not selected_outlet:
        selected_outlet = outlets.first()

    if not selected_outlet:
        logout(request)
        return redirect("main:auth")

    request.session["active_outlet_id"] = selected_outlet.pk

    subscription = (
        membership.organisation.subscriptions
        .order_by("-created_at", "-pk")
        .first()
    )

    if not subscription or not subscription.is_valid:
        return render(
            request,
            "main/subscription_expired.html",
            {
                "organisation": membership.organisation,
                "subscription": subscription,
            },
        )

    can_switch_outlet = (
        membership.role.code in ("owner", "admin", "manager")
        or membership.role.permissions.filter(
            code="outlets.switch"
        ).exists()
    )

    return render(
        request,
        "main/dashboard.html",
        {
            "page_name": "dashboard",
            "membership": membership,
            "organisation": membership.organisation,
            "role": membership.role,
            "outlets": outlets,
            "subscription": subscription,
            "selected_outlet": selected_outlet,
            "can_switch_outlet": can_switch_outlet,
        },
    )


# ---------------------------------------------------------
# SWITCH OUTLET
# ---------------------------------------------------------

@require_POST
@login_required
def switch_outlet(request):
    data = _json_body(request)
    outlet_id = data.get("outlet_id")

    membership = getattr(request, "workspace_membership", None) or _get_active_membership(request)

    if not membership:
        return _json_error(
            "Your workspace session has expired.",
            403,
        )

    from .access_control import can_switch_outlets
    can_switch = can_switch_outlets(membership)

    if not can_switch:
        return _json_error(
            "You do not have permission to switch outlets.",
            403,
        )

    if data.get("scope") == "organisation":
        if membership.role.code != "owner" or _get_allowed_outlets(membership).count() < 2:
            return _json_error("Organisation view is available to owners with multiple outlets.", 403)
        request.session["workspace_scope_organisation_id"] = membership.organisation_id
        return JsonResponse({"ok": True, "redirect_url": reverse("main:dashboard")})

    if not outlet_id:
        return _json_error("Please select an outlet.")

    try:
        outlet_id = int(outlet_id)
    except (TypeError, ValueError):
        return _json_error("Invalid outlet selection.")

    outlet = _get_allowed_outlets(membership).filter(
        pk=outlet_id
    ).first()

    if not outlet:
        return _json_error(
            "This outlet is not available to your account.",
            403,
        )

    request.session["active_outlet_id"] = outlet.pk
    request.session.pop("workspace_scope_organisation_id", None)

    return JsonResponse({
        "ok": True,
        "outlet_name": outlet.name,
    })


# ---------------------------------------------------------
# LOGOUT
# ---------------------------------------------------------

@require_POST
@login_required
def logout_view(request):
    logout(request)
    return redirect("main:auth")
