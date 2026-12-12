import json
# import re

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.text import slugify
from django.views.decorators.http import require_POST
from django.http import JsonResponse, HttpResponseForbidden
from .access_control import ORDER_MANAGEMENT_PERMISSIONS
from .audit import record_audit

from .models import (
    RoleMaster,
    PermissionMaster,
    OrganisationMembershipMaster,
)


# ---------------------------------------------------------
# PERMISSION CATALOG
# ---------------------------------------------------------

PERMISSION_GROUPS = [
    {
        "name": "Outlet switching",
        "description": "Switch between accessible outlets",
        "permissions": {"view": "outlets.switch"},
    },
    {
        "name": "Dashboard",
        "description": "View business performance",
        "permissions": {
            "view": "dashboard.view",
        },
    },
    {
        "name": "POS & Orders",
        "description": "Create and manage orders",
        "permissions": {
            "view": "orders.view",
            "create": "orders.create",
            "edit": "orders.edit",
            "delete": "orders.delete",
        },
    },
    {
        "name": "Menu management",
        "description": "Manage categories, items and pricing",
        "permissions": {
            "view": "products.view",
            "create": "products.create",
            "edit": "products.edit",
            "delete": "products.delete",
        },
    },
    {
        "name": "Kitchen",
        "description": "View and update kitchen tickets",
        "permissions": {
            "view": "kitchen.view",
            "create": None,
            "edit": "kitchen.update",
            "delete": None,
        },
    },
    {
        "name": "Dining tables",
        "description": "Add and edit dining tables",
        "permissions": {"edit": "tables.manage"},
    },
    {
        "name": "Customers",
        "description": "Manage customer profiles and history",
        "permissions": {
            "view": "customers.view",
            "create": "customers.create",
            "edit": "customers.edit",
            "delete": "customers.delete",
        },
    },
    {
        "name": "Reports",
        "description": "Access sales and financial reports",
        "permissions": {
            "view": "reports.view",
        },
    },
    {
        "name": "Finance",
        "description": "View invoices and payment records",
        "permissions": {"view": "finance.view"},
    },
    {
        "name": "Invoice printing",
        "description": "Open and print saved invoices with finance access",
        "permissions": {"view": "invoices.print"},
    },
    {
        "name": "Settings",
        "description": "Manage organisation and outlet settings",
        "permissions": {
            "view": "settings.view",
            "create": "settings.create",
            "edit": "settings.edit",
            "delete": "settings.delete",
        },
    },
    {
        "name": "Administration",
        "description": "Manage team members and access",
        "permissions": {
            "view": "staff.view",
            "create": "staff.create",
            "edit": "staff.edit",
            "delete": "staff.delete",
        },
    },
]


ACTION_LABELS = {
    "view": "View",
    "create": "Create",
    "edit": "Edit",
    "delete": "Delete",
}


LEGACY_PERMISSIONS = {
    "pos.use": ("Use POS", "POS"),
    "orders.manage": ("Manage orders", "Orders"),
    "products.manage": ("Manage products", "Products"),
    "customers.manage": ("Manage customers", "Customers"),
    "staff.manage": ("Manage staff", "Administration"),
    "settings.manage": ("Manage settings", "Settings"),
    "outlets.switch": ("Switch between outlets", "Administration"),
}


# Older permissions are expanded for display so existing roles
# continue to show their previously saved access.
LEGACY_EXPANSIONS = {
    "pos.use": ["orders.create"],
    "orders.view": ["kitchen.view"],
    "orders.manage": ORDER_MANAGEMENT_PERMISSIONS,
    "products.manage": [
        "products.create",
        "products.edit",
        "products.delete",
    ],
    "customers.manage": [
        "customers.create",
        "customers.edit",
        "customers.delete",
    ],
    "staff.manage": [
        "staff.view",
        "staff.create",
        "staff.edit",
        "staff.delete",
    ],
    "settings.manage": [
        "settings.view",
        "settings.create",
        "settings.edit",
        "settings.delete",
    ],
}

def _all_visible_codes():
    codes = set()

    for group in PERMISSION_GROUPS:
        codes.update(
            code
            for code in group["permissions"].values()
            if code
        )

    return codes


def _ensure_permission_catalog():
    """
    Create missing permission records without deleting or
    changing existing permission records.
    """

    definitions = {}

    for group in PERMISSION_GROUPS:
        for code in group["permissions"].values():
            if code:
                action = next(
                    (
                        key
                        for key, value in group["permissions"].items()
                        if value == code
                    ),
                    "view",
                )

                definitions[code] = (
                    f"{group['name']} - {ACTION_LABELS[action]}",
                    group["name"],
                )

    definitions.update(LEGACY_PERMISSIONS)

    for code, (name, module) in definitions.items():
        PermissionMaster.objects.get_or_create(
            code=code,
            defaults={
                "name": name,
                "module": module,
            },
        )


def _expanded_codes(saved_codes):
    """
    Expand legacy permissions into the granular permissions
    displayed in the permission table.
    """

    result = set(saved_codes)

    for legacy_code, expanded in LEGACY_EXPANSIONS.items():
        if legacy_code in saved_codes and not result.intersection(expanded):
            result.update(expanded)

    return result


def _legacy_codes_for(selected_codes):
    """
    Keep old page-level permission checks compatible while
    saving the newer granular permission codes.
    """

    result = set()

    if "orders.create" in selected_codes:
        result.add("pos.use")

    if selected_codes.intersection({
        "products.create",
        "products.edit",
        "products.delete",
    }):
        result.add("products.manage")

    if selected_codes.intersection({
        "customers.create",
        "customers.edit",
        "customers.delete",
    }):
        result.add("customers.manage")

    if selected_codes.intersection({
        "staff.create",
        "staff.edit",
        "staff.delete",
    }):
        result.add("staff.manage")

    if selected_codes.intersection({
        "settings.create",
        "settings.edit",
        "settings.delete",
    }):
        result.add("settings.manage")

    return result


def _json_body(request):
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


def _get_actor(request):
    """
    Only the Organisation Owner can manage roles and permissions.
    """
    membership = getattr(
        request,
        "workspace_membership",
        None,
    )

    if not membership or not membership.is_active:
        return None

    if membership.role.code != "owner":
        return None

    return membership


def _get_role_for_organisation(request, role_id):
    membership = _get_actor(request)

    if not membership:
        return None

    return RoleMaster.objects.filter(
        pk=role_id,
        organisation_id=membership.organisation_id,
    ).first()


def permissions_page(request):
    membership = _get_actor(request)

    if not membership:
        return HttpResponseForbidden("Only the organisation Owner can manage roles and permissions.")

    roles = (
        RoleMaster.objects.filter(
            organisation_id=membership.organisation_id,
        )
        .prefetch_related("permissions")
        .order_by("created_at", "name")
    )

    selected_role_id = request.GET.get("role_id")

    selected_role = None

    if selected_role_id:
        selected_role = roles.filter(
            pk=selected_role_id
        ).first()

    if not selected_role:
        selected_role = roles.filter(
            code="owner"
        ).first()

    if not selected_role:
        selected_role = roles.first()

    if not selected_role:
        return render(
            request,
            "main/permissions.html",
            {
                "page_name": "permissions",
                "roles": [],
                "selected_role": None,
                "permission_groups": [],
                "can_edit_role": False,
            },
        )

    saved_codes = set(
        selected_role.permissions.values_list(
            "code",
            flat=True,
        )
    )

    display_codes = (
        _all_visible_codes()
        if selected_role.code == "owner"
        else _expanded_codes(saved_codes)
    )

    can_edit_role = (
        not selected_role.is_system
        and selected_role.code not in ("owner", "admin", "staff")
    )

    permission_groups = []

    for group in PERMISSION_GROUPS:
        actions = []

        for action in ("view", "create", "edit", "delete"):
            code = group["permissions"].get(action)

            actions.append({
                "key": action,
                "label": ACTION_LABELS[action],
                "code": code,
                "checked": bool(
                    code and code in display_codes
                ),
                "disabled": (
                    not can_edit_role
                    or not code
                ),
            })

        permission_groups.append({
            "name": group["name"],
            "description": group["description"],
            "actions": actions,
        })

    return render(
        request,
        "main/permissions.html",
        {
            "page_name": "permissions",
            "roles": roles,
            "selected_role": selected_role,
            "permission_groups": permission_groups,
            "can_edit_role": can_edit_role,
        },
    )


# ---------------------------------------------------------
# CREATE ROLE
# ---------------------------------------------------------

@require_POST
def create_role(request):
    membership = _get_actor(request)

    if not membership:
        return _json_error(
            "Only the organisation Owner can create roles.",
            403,
        )

    data = _json_body(request)

    name = data.get("name", "")

    if not isinstance(name, str):
        return _json_error("Invalid role name.")

    name = name.strip()

    if not name:
        return _json_error("Role name is required.")

    if len(name) > 100:
        return _json_error("Role name cannot exceed 100 characters.")

    if slugify(name) in {"owner", "admin", "manager", "staff"}:
        return _json_error(
            "This name is reserved for a system role."
        )

    if RoleMaster.objects.filter(
        organisation=membership.organisation,
        name__iexact=name,
    ).exists():
        return _json_error(
            "A role with this name already exists."
        )

    base_code = slugify(name)[:60]

    if not base_code:
        return _json_error("Please enter a valid role name.")

    code = base_code
    counter = 2

    while RoleMaster.objects.filter(
        organisation=membership.organisation,
        code=code,
    ).exists():
        suffix = f"-{counter}"
        code = f"{base_code[:60 - len(suffix)]}{suffix}"
        counter += 1

    role = RoleMaster.objects.create(
        organisation=membership.organisation,
        name=name,
        code=code,
        is_system=False,
    )
    record_audit("role.created", membership.organisation_id, request.user.pk, role.pk)

    return JsonResponse({
        "ok": True,
        "message": "Role created successfully.",
        "role_id": role.pk,
        "redirect_url": f"?role_id={role.pk}",
    }, status=201)


# ---------------------------------------------------------
# SAVE ROLE PERMISSIONS
# ---------------------------------------------------------

@require_POST
def save_role_permissions(request, role_id):
    membership = _get_actor(request)

    if not membership:
        return _json_error(
            "Only the organisation Owner can manage role permissions.",
            403,
        )

    data = _json_body(request)
    submitted_codes = data.get("permissions")

    if not isinstance(submitted_codes, list):
        return _json_error("Invalid permissions data.")

    if len(submitted_codes) > 100:
        return _json_error("Too many permissions submitted.")

    if not all(
        isinstance(code, str)
        for code in submitted_codes
    ):
        return _json_error("Invalid permission code.")

    selected_codes = set(submitted_codes)

    allowed_codes = _all_visible_codes()

    if not selected_codes.issubset(allowed_codes):
        return _json_error(
            "One or more submitted permissions are invalid."
        )

    with transaction.atomic():

        role = (
            RoleMaster.objects.select_for_update()
            .filter(
                pk=role_id,
                organisation_id=membership.organisation_id,
            )
            .first()
        )

        if not role:
            return _json_error("Role not found.", 404)

        if role.is_system or role.code in (
            "owner",
            "admin",
            "staff",
        ):
            return _json_error(
                "System role permissions cannot be changed.",
                403,
            )

        # Preserve existing hidden permissions such as outlets.switch.
        existing_codes = set(
            role.permissions.values_list("code", flat=True)
        )

        hidden_codes = existing_codes - allowed_codes - set(LEGACY_EXPANSIONS)

        final_codes = (
            selected_codes
            | _legacy_codes_for(selected_codes)
            | hidden_codes
        )

        if selected_codes:
            _ensure_permission_catalog()
        permission_objects = PermissionMaster.objects.filter(
            code__in=final_codes
        )

        role.permissions.set(permission_objects)
        record_audit("role.permissions_changed", membership.organisation_id, request.user.pk, role.pk)

    return JsonResponse({
        "ok": True,
        "message": "Role permissions saved successfully.",
    })


# ---------------------------------------------------------
# DELETE CUSTOM ROLE
# ---------------------------------------------------------

@require_POST
def delete_role(request, role_id):
    membership = _get_actor(request)

    if not membership:
        return _json_error(
            "Only the organisation Owner can delete roles.",
            403,
        )

    with transaction.atomic():

        role = (
            RoleMaster.objects.select_for_update()
            .filter(
                pk=role_id,
                organisation_id=membership.organisation_id,
            )
            .first()
        )

        if not role:
            return _json_error("Role not found.", 404)

        if role.is_system or role.code in (
            "owner",
            "admin",
            "staff",
        ):
            return _json_error(
                "System roles cannot be deleted.",
                403,
            )

        if OrganisationMembershipMaster.objects.filter(
            organisation_id=membership.organisation_id,
            role=role,
        ).exists():
            return _json_error(
                "This role is assigned to team members. Reassign those members before deleting it.",
                409,
            )

        role_id = role.pk
        role.delete()
        record_audit("role.deleted", membership.organisation_id, request.user.pk, role_id)

    return JsonResponse({
        "ok": True,
        "message": "Role deleted successfully.",
        "redirect_url": "?",
    })
