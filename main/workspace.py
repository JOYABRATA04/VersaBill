
"""Shared, tenant-scoped context for the authenticated application shell."""

from math import ceil

from django.db.models import Q
from django.utils import timezone
from .access_control import can_switch_outlets, get_active_membership, get_allowed_outlets, organisation_scope_active, role_permission_codes

from .models import (
    NotificationMaster,
    PermissionMaster,
)


def workspace_context(request):
    """Expose only the signed-in user's active organisation and allowed outlets."""

    empty = {
        "workspace_membership": None,
        "workspace_organisation": None,
        "workspace_outlets": [],
        "workspace_selected_outlet": None,
        "workspace_can_switch_outlet": False,
        "workspace_is_organisation_admin": False,
        "workspace_profile_name": "",
        "workspace_profile_initials": "",
        "workspace_notifications": [],
        "workspace_has_unread_notifications": False,
        "workspace_trial_days_remaining": None,
        "workspace_nav": {},
        "workspace_organisation_scope": False,
        "workspace_can_view_organisation": False,
    }

    user = getattr(request, "user", None)

    if not user or not user.is_authenticated:
        return empty

    membership = getattr(request, "workspace_membership", None) or get_active_membership(request)

    if not membership:
        return empty

    organisation = membership.organisation
    role = membership.role

    # Temporary role-based classification.
    # We will migrate actual authorisation to permission policies.
    is_admin = role.code in ("owner", "admin", "manager")

    # Retrieve only outlets belonging to this organisation.
    outlets_qs = getattr(request, "workspace_outlets", None)
    if outlets_qs is None:
        outlets_qs = get_allowed_outlets(membership)

    outlets = list(outlets_qs)
    organisation_scope = getattr(request, "workspace_organisation_scope", None)
    if organisation_scope is None:
        organisation_scope = organisation_scope_active(request, membership, outlets_qs)

    # Validate the selected outlet against the user's allowed outlets.
    selected_outlet_id = request.session.get("active_outlet_id")

    selected_outlet = next(
        (
            outlet for outlet in outlets
            if str(outlet.pk) == str(selected_outlet_id)
        ),
        None,
    )

    owner = role.code == "owner"
    codes = set(PermissionMaster.objects.values_list("code", flat=True)) if owner else role_permission_codes(membership)
    has_outlet = bool(selected_outlet) and not organisation_scope
    nav = {
        "dashboard": "dashboard.view" in codes and (has_outlet or organisation_scope),
        "pos": "pos.use" in codes and has_outlet,
        "orders": "orders.view" in codes and has_outlet,
        "kitchen": has_outlet and (owner or "kitchen.view" in codes or "orders.view" in codes),
        "products": "products.view" in codes,
        "products_outlet": "products.view" in codes and has_outlet,
        "inventory": "inventory.view" in codes and (has_outlet or organisation_scope),
        "customers": "customers.view" in codes and has_outlet,
        "staff": "staff.manage" in codes and (has_outlet or organisation_scope),
        "permissions": owner and "staff.manage" in codes,
        "reports": "reports.view" in codes and (has_outlet or organisation_scope),
        "finance": ("finance.view" in codes or (
            role.code in {"owner", "admin"} and "orders.view" in codes
        )) and (has_outlet or organisation_scope),
        "organisation": owner,
        "outlet": role.code in ("owner", "admin", "manager") and (has_outlet or organisation_scope),
        "tax": "settings.manage" in codes,
        "settings": "settings.manage" in codes and has_outlet,
        "print": "settings.manage" in codes and (has_outlet or organisation_scope),
        "payment_types": owner,
    }
    can_switch_outlet = can_switch_outlets(membership)

    # Profile information.
    full_name = (
        membership.display_name
        or user.get_full_name().strip()
        or user.login_email
        or user.username
    )

    initials = "".join(
        part[0] for part in full_name.split()[:2]
    ).upper() or "VB"

    # Subscription information.
    # This is a temporary lookup; a dedicated subscription service
    # will be introduced in the subscription implementation phase.
    now = timezone.now()

    subscription = getattr(request, "workspace_subscription", None)

    trial_days_remaining = None

    if (
        is_admin
        and subscription
        and subscription.status == "trial"
    ):
        remaining_seconds = (
            subscription.ends_at - now
        ).total_seconds()

        trial_days_remaining = max(
            0,
            ceil(remaining_seconds / 86400),
        )

    # Organisation-wide and user-specific notifications.
    notification_filter = (
        Q(recipient__isnull=True)
        | Q(recipient=user)
    )

    scoped_notifications = NotificationMaster.objects.filter(
        organisation=organisation,
    ).filter(notification_filter)
    notifications = list(scoped_notifications.order_by("-created_at")[:8])
    # The bell needs a boolean. Search older rows only when the visible slice
    # cannot already answer it.
    has_unread = any(not row.read_at for row in notifications)
    if not has_unread and len(notifications) == 8:
        has_unread = scoped_notifications.filter(read_at__isnull=True).exists()

    return {
        **empty,
        "workspace_membership": membership,
        "workspace_nav": nav,
        "workspace_organisation_scope": organisation_scope,
        "workspace_can_view_organisation": role.code == "owner" and len(outlets) > 1,
        "workspace_organisation": organisation,
        "workspace_outlets": outlets,
        "workspace_selected_outlet": selected_outlet,
        "workspace_can_switch_outlet": can_switch_outlet,
        "workspace_is_organisation_admin": is_admin,
        "workspace_profile_name": full_name,
        "workspace_profile_initials": initials,
        "workspace_notifications": notifications,
        "workspace_has_unread_notifications": has_unread,
        "workspace_trial_days_remaining": trial_days_remaining,
    }
