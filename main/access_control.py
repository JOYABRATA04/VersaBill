
from functools import wraps

from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.urls import reverse

from .models import (
    AuthenticatorDevice, LicenseMaster, LicenseUsage,
    OrganisationMembershipMaster,
    OutletMaster,
    SubscriptionMaster,
)

ORDER_MANAGEMENT_PERMISSIONS = {
    "orders.edit", "orders.delete", "kitchen.update", "tables.manage", "invoices.print",
}
STAFF_MANAGEMENT_PERMISSIONS = {"staff.create", "staff.edit", "staff.delete"}


# ---------------------------------------------------------
# ACCESS CONTROL HELPERS
# ---------------------------------------------------------

def _access_error(message, status=403):
    """Return a JSON error for API requests or an HTTP error for pages."""

    return JsonResponse(
        {
            "ok": False,
            "error": message,
        },
        status=status,
    )


def _is_api_request(request):
    """Identify requests expecting a JSON response."""

    return (
        getattr(request, "workspace_api", False)
        or request.content_type == "application/json"
        or "application/json" in request.headers.get("Accept", "")
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def _deny(request, message, status=403):
    """Return the appropriate error response."""

    if _is_api_request(request):
        return _access_error(message, status)

    return HttpResponseForbidden(message)


# ---------------------------------------------------------
# 1. ACTIVE ORGANISATION MEMBERSHIP
# ---------------------------------------------------------

# UI locks and server checks share these route names. Role checks always run first.
PLAN_ROUTES = {
    "kitchen": "kitchen", "restaurant_advance": "kitchen", "restaurant_kot_print": "kitchen",
    "tables": "tables", "restaurant_table_save": "tables", "restaurant_table_picker": "tables",
    "reservation": "tables", "inventory": "inventory", "inventory_action": "inventory",
    "permissions": "roles", "create_role": "roles", "save_role_permissions": "roles",
    "delete_role": "roles", "reports": "reports",
}
LIMIT_MESSAGES = {
    "daily_users": "All daily user slots are in use. Slots reset at midnight IST.",
    "daily_orders": "The daily order limit has been reached. It resets at midnight IST.",
    "max_outlets": "The current or scheduled plan has no available outlet slots.",
}


class PlanLimit(Exception):
    """Leave the checkout transaction before returning a quota denial."""


def plan_denied(request, feature):
    label = str(LicenseMaster._meta.get_field(feature).verbose_name)
    message = LIMIT_MESSAGES.get(feature, f"{label} is not included in this plan.")
    message += " Upgrade your plan or contact Minty Administration."
    if _is_api_request(request):
        return JsonResponse({"ok": False, "error": message, "plan_lock": feature}, status=402)
    return render(request, "main/feature_unavailable.html",
                  {"feature_name": label, "plan_message": message, "plan_lock": feature}, status=402)


def outlet_limit_reached(organisation, *, lock=True):
    # The activation form and outlet creators use the same parent lock.
    if lock:
        type(organisation).objects.select_for_update().only("pk").get(pk=organisation.pk)
    limit = SubscriptionMaster.objects.filter(
        organisation=organisation, status="active", ends_at__gt=timezone.now(), license__max_outlets__gt=0,
    ).order_by("license__max_outlets").values_list("license__max_outlets", flat=True).first()
    return bool(limit and organisation.outlets.filter(is_active=True).count() >= limit)


def admit_daily_user(request, grant):
    if not grant.daily_users:
        return True
    day = timezone.localdate()
    user_id = request.user.pk
    # Only cache a successful, append-only seat claim. The current license,
    # validity, role and tenant are still read from the database every time.
    claim = [grant.organisation_id, grant.pk, user_id, day.isoformat()]
    if request.session.get("minty_daily_claim") == claim:
        return True
    # An idle tab must never reserve a seat after midnight or a plan change.
    if getattr(request.resolver_match, "url_name", "") == "notification_feed":
        return False
    with transaction.atomic():
        usage, _ = LicenseUsage.objects.select_for_update().get_or_create(
            organisation_id=grant.organisation_id, day=day,
        )
        if user_id not in usage.users[:grant.daily_users]:
            if len(usage.users) >= grant.daily_users:
                return False
            usage.users.append(user_id)
            usage.save(update_fields=["users"])
    request.session["minty_daily_claim"] = claim
    request.plan_usage = usage
    return True


def order_limit_reached(request):
    grant = request.workspace_license
    if not grant.daily_orders:
        return False
    usage = getattr(request, "plan_usage", None)
    if usage:
        return usage.orders >= grant.daily_orders
    return LicenseUsage.objects.filter(organisation_id=grant.organisation_id, day=timezone.localdate(),
                                       orders__gte=grant.daily_orders).exists()


def count_sale(request, completed_at):
    # Called once per non-replayed sale, inside the payment/stock transaction.
    grant = request.workspace_license
    if not grant.is_valid:
        raise ValidationError("Your subscription changed. Reload before accepting payment.")
    if not grant.daily_orders:
        return
    scope = {"organisation_id": grant.organisation_id, "day": timezone.localdate(completed_at)}
    if not grant.daily_users or scope["day"] != timezone.localdate():
        LicenseUsage.objects.get_or_create(**scope)
    if not LicenseUsage.objects.filter(**scope, orders__lt=grant.daily_orders).update(orders=F("orders") + 1):
        raise PlanLimit("daily_orders")


def get_active_membership(request):
    """
    Retrieve the current user's active membership.

    Validates:
    - Membership belongs to the logged-in user.
    - Membership is active.
    - Organisation is active.
    - Role belongs to the same organisation.
    """

    if not request.user.is_authenticated:
        return None

    membership_id = request.session.get("active_membership_id")

    if not membership_id:
        return None

    return (
        OrganisationMembershipMaster.objects.filter(
            pk=membership_id,
            user=request.user,
            user__is_active=True,
            is_active=True,
            organisation__is_active=True,
            role__organisation_id=F("organisation_id"),
        )
        .select_related(
            "organisation",
            "role",
        )
        .first()
    )


# ---------------------------------------------------------
# 2. VALID SUBSCRIPTION
# ---------------------------------------------------------

def get_valid_subscription(organisation):
    """
    Return a currently valid trial or active subscription.

    An expired or cancelled subscription is never accepted.
    """

    now = timezone.now()

    subscription = (
        SubscriptionMaster.objects.select_related("license").defer(
            "license__payment_reference", "license__confirmed_by", "license__amount_paid",
        ).filter(
            organisation=organisation,
            status__in=[
                SubscriptionMaster.STATUS_TRIAL,
                SubscriptionMaster.STATUS_ACTIVE,
            ],
            starts_at__lte=now,
            ends_at__gt=now,
        )
        .order_by("-created_at", "-pk")
        .first()
    )
    grant = getattr(subscription, "license", None)
    return subscription if grant and grant.is_valid else None


# ---------------------------------------------------------
# 3. ACCESSIBLE OUTLETS
# ---------------------------------------------------------

def get_allowed_outlets(membership):
    """
    Return only active outlets accessible to this membership.

    Owner and Admin:
        All active outlets in their organisation.

    Other roles:
        Only outlets explicitly assigned to them.
    """

    queryset = OutletMaster.objects.filter(
        organisation_id=membership.organisation_id,
        organisation__is_active=True,
        is_active=True,
    )

    if membership.role.code in ("owner", "admin"):
        return queryset.order_by("name", "pk")

    return (
        queryset.filter(
            user_assignments__membership=membership,
            user_assignments__is_active=True,
            user_assignments__membership__is_active=True,
            user_assignments__membership__user_id=membership.user_id,
        )
        .distinct()
        .order_by("name", "pk")
    )


def get_active_outlet(request, membership, allowed_outlets=None):
    """
    Resolve the selected outlet from the session.

    If there is no selected outlet, select the first accessible outlet.
    If the session contains an invalid outlet ID, reject it rather
    than silently switching the user to another outlet.
    """

    if allowed_outlets is None:
        allowed_outlets = get_allowed_outlets(membership)

    selected_outlet_id = request.session.get("active_outlet_id")

    # A full workspace page also needs the switcher. Evaluate its authorised
    # queryset once and let the template reuse Django's request-local result.
    route = getattr(getattr(request, "resolver_match", None), "url_name", None)
    shell = (request.method == "GET" and route in {
        "dashboard", "pos", "orders", "order_detail", "kitchen", "reports",
        "invoices", "payments", "customers", "inventory", "items",
    } and "fragment" not in request.GET and "export" not in request.GET
        and can_switch_outlets(membership))
    if shell:
        choices = list(allowed_outlets)
        if not selected_outlet_id:
            if choices:
                request.session["active_outlet_id"] = choices[0].pk
                return choices[0]
            return None
        outlet = next((row for row in choices if str(row.pk) == str(selected_outlet_id)), None)
        if not outlet:
            request.session.pop("active_outlet_id", None)
        return outlet

    if selected_outlet_id:
        outlet = allowed_outlets.filter(
            pk=selected_outlet_id
        ).first()

        if not outlet:
            request.session.pop("active_outlet_id", None)
            return None

        return outlet

    outlet = allowed_outlets.first()

    if outlet:
        request.session["active_outlet_id"] = outlet.pk

    return outlet


# ---------------------------------------------------------
# 4. ROLE PERMISSION
# ---------------------------------------------------------

def role_permission_codes(membership):
    codes = getattr(membership, "_workspace_permission_codes", None)
    if codes is None:
        codes = frozenset(membership.role.permissions.values_list("code", flat=True))
        if getattr(membership, "_workspace_request", False):
            membership._workspace_permission_codes = codes
    return codes


def has_permission(membership, permission_code):
    """
    Check whether the membership's role has a permission.

    Permission is checked through the role belonging to the
    same organisation as the membership.
    """

    if not membership or not permission_code or not membership.is_active:
        return False

    if membership.role.organisation_id != membership.organisation_id:
        return False

    if membership.role.code == OrganisationMembershipMaster.ROLE_OWNER:
        return True

    codes = role_permission_codes(membership)
    if permission_code == "kitchen.view":
        # Existing orders viewers retain the kitchen access they already had.
        return "kitchen.view" in codes or "orders.view" in codes
    if permission_code == "finance.view" and membership.role.code == "admin":
        return bool(codes.intersection(("finance.view", "orders.view")))

    for legacy, specific in (
        ("staff.manage", STAFF_MANAGEMENT_PERMISSIONS),
        ("orders.manage", ORDER_MANAGEMENT_PERMISSIONS),
    ):
        if permission_code in specific:
            return permission_code in codes or (legacy in codes and not codes.intersection(specific))

    return permission_code in codes


def can_switch_outlets(membership):
    return bool(membership and (
        membership.role.code in ("owner", "admin", "manager")
        or has_permission(membership, "outlets.switch")
    ))


def organisation_scope_active(request, membership, allowed_outlets=None):
    if (request.session.get("workspace_scope_organisation_id") != membership.organisation_id
            or membership.role.code != "owner"):
        return False
    if allowed_outlets is None:
        allowed_outlets = get_allowed_outlets(membership)
    if allowed_outlets.count() < 2:
        request.session.pop("workspace_scope_organisation_id", None)
        return False
    return True


# ---------------------------------------------------------
# 5. WORKSPACE ACCESS DECORATOR
# ---------------------------------------------------------

def workspace_required(
    permission=None,
    require_outlet=True,
    require_subscription=True,
    allow_organisation_scope=False,
    api=False,
):
    """
    Central access-control decorator for organisation pages and APIs.

    Checks:
    1. Authentication.
    2. Active organisation membership.
    3. Active organisation.
    4. Valid subscription.
    5. Selected outlet belongs to the organisation and is accessible.
    6. Required role permission.

    Available on the view:
        request.workspace_membership
        request.workspace_organisation
        request.workspace_subscription
        request.workspace_outlets
        request.workspace_outlet
    """

    def decorator(view_func):

        @wraps(view_func)
        def wrapped_view(request, *args, **kwargs):
            if api:
                request.workspace_api = True
                if not request.user.is_authenticated:
                    return _access_error("Authentication required.", 401)

            # ---------------------------------------------
            # CHECK 1: ACTIVE MEMBERSHIP
            # ---------------------------------------------

            membership = getattr(request, "workspace_membership", None) or get_active_membership(request)

            if not membership:
                if api:
                    return _access_error("No active organisation membership found.")
                logout(request)

                return redirect("main:auth")

            membership._workspace_request = True
            organisation = membership.organisation

            # ---------------------------------------------
            # CHECK 2: ACTIVE ORGANISATION
            # ---------------------------------------------

            if not organisation.is_active:
                logout(request)

                return redirect("main:auth")

            # ---------------------------------------------
            # CHECK 3: VALID SUBSCRIPTION
            # ---------------------------------------------

            subscription = None

            if require_subscription:
                subscription = get_valid_subscription(
                    organisation
                )

                if not subscription:
                    if _is_api_request(request):
                        return _access_error(
                            "Your organisation subscription has expired.",
                            402,
                        )

                    return render(
                        request,
                        "main/subscription_expired.html",
                        {
                            "organisation": organisation, "organisation_name": organisation.name,
                            "renew_url": reverse("contact"), "logout_url": reverse("main:logout"),
                            "subscription": (
                                organisation.subscriptions
                                .order_by("-created_at", "-pk")
                                .first()
                            ),
                        },
                        status=402,
                    )

            # ---------------------------------------------
            # CHECK 4: ACCESSIBLE OUTLETS
            # ---------------------------------------------

            allowed_outlets = getattr(request, "workspace_outlets", None)
            if allowed_outlets is None:
                allowed_outlets = get_allowed_outlets(membership)
            selected_outlet = None

            if permission and not has_permission(membership, permission):
                return _deny(request, "You do not have permission to access this module.", 403)

            organisation_scope = organisation_scope_active(request, membership, allowed_outlets)
            if require_outlet and not allow_organisation_scope and organisation_scope:
                if request.method not in ("GET", "HEAD") or _is_api_request(request):
                    return _deny(request, "Select an outlet before performing this action.", 403)
                return render(request, "main/select-outlet.html", {"outlets": allowed_outlets})

            if require_outlet:
                selected_outlet = get_active_outlet(
                    request,
                    membership,
                    allowed_outlets,
                )

                if not selected_outlet:
                    return _deny(
                        request,
                        "No accessible outlet is selected. "
                        "Please select an outlet assigned to your account.",
                        403,
                    )

            # ---------------------------------------------
            # CHECK 5: ROLE PERMISSION
            # ---------------------------------------------

            # ---------------------------------------------
            # ATTACH VERIFIED WORKSPACE CONTEXT
            # ---------------------------------------------

            request.workspace_membership = membership
            request.workspace_organisation = organisation
            request.workspace_subscription = subscription
            request.workspace_outlets = allowed_outlets
            request.workspace_outlet = selected_outlet
            request.workspace_organisation_scope = organisation_scope

            # ---------------------------------------------
            # ALL CHECKS PASSED
            # ---------------------------------------------

            if subscription:
                grant = request.workspace_license = subscription.license
                route = getattr(request.resolver_match, "url_name", "")
                feature = PLAN_ROUTES.get(route)
                if route == "pos_receipt" and "kot" in request.GET:
                    feature = "kitchen"
                if feature and not getattr(grant, feature):
                    return plan_denied(request, feature)
                if not admit_daily_user(request, grant):
                    return plan_denied(request, "daily_users")
            response = view_func(request, *args, **kwargs)
            # Keep scoped receipts, live tickets and workspace data out of shared caches.
            add_never_cache_headers(response)
            return response

        return wrapped_view if api else login_required(wrapped_view)

    return decorator


VERIFICATION_SECONDS = 15 * 60


def is_recent(timestamp):
    return isinstance(timestamp, (int, float)) and (
        0 <= timezone.now().timestamp() - timestamp <= VERIFICATION_SECONDS
    )


def has_recent_verification(request, device_version):
    if device_version is None:
        return is_recent(request.session.get("otp_verified_at"))
    return (
        request.session.get("authenticator_scope")
        == [request.workspace_membership.pk, str(device_version), request.session.get("otp_verified_at")]
        and is_recent(request.session.get("authenticator_verified_at"))
    )


def recent_verification_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            version = AuthenticatorDevice.objects.filter(user=request.user).values_list("version", flat=True).first()
            if not has_recent_verification(request, version):
                message = "Verify with your authenticator to continue."
                if _is_api_request(request):
                    return JsonResponse({
                        "ok": False, "error": message, "code": "verification_required",
                    }, status=403)
                return HttpResponseForbidden(message)
        return view_func(request, *args, **kwargs)
    return wrapped


# ---------------------------------------------------------
# OPTIONAL: CHECK PERMISSION WITHOUT DECORATOR
# ---------------------------------------------------------

def user_has_workspace_permission(request, permission_code):
    """
    Useful inside templates' supporting views or conditional
    business logic. Never use this instead of protecting the view.
    """

    membership = get_active_membership(request)

    if not membership:
        return False

    return has_permission(
        membership,
        permission_code,
    )


# ---------------------------------------------------------
# 6. ORGANISATION OWNER ONLY
# ---------------------------------------------------------

def organisation_owner_required(view_func):
    """
    Restrict access strictly to the active organisation owner.

    This does not use Django staff/superuser status or
    configurable role permissions.
    """

    @workspace_required(require_outlet=False)
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):

        membership = request.workspace_membership

        if (
            membership.role.code != "owner"
            or membership.role.organisation_id != membership.organisation_id
        ):
            return _deny(
                request,
                "Only the organisation owner can manage these settings.",
                403,
            )

        return view_func(request, *args, **kwargs)

    return wrapped_view
