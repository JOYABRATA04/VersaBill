
from django.contrib import messages
from django.shortcuts import render, redirect
from django.views.decorators.http import require_http_methods

from . import auth as auth_views
from . import user as user_management
from . import role_permissions
from .access_control import workspace_required, organisation_owner_required, can_switch_outlets, organisation_scope_active, recent_verification_required
from .models import OrganisationMembershipMaster, OrganisationPOSSettingsMaster
from django.http import HttpResponseForbidden
from . import organisation_settings as organisation_settings_module
from . import outlet_management as outlet_management_module
from . import gst as gst_management
from . import printing as printing_module
from . import payment_types as payment_types_module
from . import category_management
from . import item_management
from . import coupon_management
from . import pos as pos_module


# =========================================================
# AUTHENTICATION
# =========================================================

def auth(request):
    return auth_views.auth_page(request)


# =========================================================
# DASHBOARD
# =========================================================

@workspace_required(permission="dashboard.view", allow_organisation_scope=True)
def dashboard(request):
    membership = request.workspace_membership

    can_switch_outlet = can_switch_outlets(membership)

    return render(
        request,
        "main/dashboard.html",
        {
            "page_name": "dashboard",
            "membership": membership,
            "organisation": request.workspace_organisation,
            "role": membership.role,
            "outlets": request.workspace_outlets,
            "subscription": request.workspace_subscription,
            "selected_outlet": request.workspace_outlet,
            "can_switch_outlet": can_switch_outlet,
        },
    )


# =========================================================
# OUTLET SWITCHING
# =========================================================

@workspace_required(require_outlet=False)
def switch_outlet(request):
    return auth_views.switch_outlet(request)


# =========================================================
# POS & OPERATIONS
# =========================================================

@workspace_required(permission="pos.use", require_outlet=True)
def pos(request):
    return pos_module.pos_page(request)


@workspace_required(permission="orders.view", allow_organisation_scope=True)
def orders(request):
    return render(
        request,
        "main/orders.html",
        {"page_name": "orders"},
    )


@workspace_required(permission="orders.view", allow_organisation_scope=True)
def kitchen(request):
    return render(
        request,
        "main/kitchen.html",
        {"page_name": "kitchen"},
    )


@workspace_required(permission="orders.view", allow_organisation_scope=True)
def reservation(request):
    return render(
        request,
        "main/reservations.html",
        {"page_name": "reservation"},
    )


# =========================================================
# PRODUCTS & MENU
# =========================================================

@workspace_required(
    permission="products.view",
    require_outlet=False,
)
def categories(request):

    return category_management.categories_page(request)


@workspace_required(permission="products.view", require_outlet=False)
def items(request):
    return item_management.items_page(request)


@workspace_required(permission="products.manage", require_outlet=False)
def search_item_images(request):
    return item_management.search_item_images(request)

@workspace_required(permission="products.manage",require_outlet=False,)
def search_hsn_sac(request):
    return item_management.search_hsn_sac(request)

@workspace_required(permission="products.manage", require_outlet=False)
def create_item(request):
    return item_management.create_item(request)


@workspace_required(permission="products.manage", require_outlet=False)
def toggle_item_status(request, item_id):
    return item_management.toggle_item_status(request, item_id)


@workspace_required(permission="products.view", allow_organisation_scope=True)
def addons(request):
    return render(
        request,
        "main/addons.html",
        {"page_name": "addons"},
    )

# =========================================================
# COUPON MANAGEMENT
# =========================================================

@workspace_required(permission="products.view", allow_organisation_scope=True)
def coupons(request):
    return coupon_management.coupons_page(request)


@workspace_required(permission="products.manage", allow_organisation_scope=True)
def create_coupon(request):
    return coupon_management.create_coupon(request)


@workspace_required(permission="products.manage", allow_organisation_scope=True)
def edit_coupon(request, coupon_id):
    return coupon_management.edit_coupon(request, coupon_id)


@workspace_required(permission="products.manage", allow_organisation_scope=True)
def toggle_coupon(request, coupon_id):
    return coupon_management.toggle_coupon(request, coupon_id)

# =========================================================
# CUSTOMERS & BILLING
# =========================================================

@workspace_required(permission="orders.view", allow_organisation_scope=True)
def tables(request):
    return render(
        request,
        "main/tables.html",
        {"page_name": "tables"},
    )


@workspace_required(permission="customers.view", allow_organisation_scope=True)
def customers(request):
    return render(
        request,
        "main/customers.html",
        {"page_name": "customers"},
    )


@workspace_required(permission="orders.view", allow_organisation_scope=True)
def invoices(request):
    return render(
        request,
        "main/invoices.html",
        {"page_name": "invoices"},
    )


@workspace_required(permission="orders.view", allow_organisation_scope=True)
def payments(request):
    return render(
        request,
        "main/payments.html",
        {"page_name": "payments"},
    )


# =========================================================
# USER MANAGEMENT
# =========================================================

@workspace_required(permission="staff.manage", allow_organisation_scope=True)
def users(request):
    if organisation_scope_active(request, request.workspace_membership, request.workspace_outlets):
        members = OrganisationMembershipMaster.objects.filter(
            organisation=request.workspace_organisation,
            role__organisation_id=request.workspace_organisation.pk,
        ).select_related("user", "role").prefetch_related("outlet_assignments__outlet").order_by("user__username")
        return render(request, "main/organisation-management.html", {
            "management_page": "users", "members": members,
            "outlets": request.workspace_outlets,
        })
    return user_management.users_page(request)


@workspace_required(permission="staff.create")
@recent_verification_required
def create_staff(request):
    return user_management.create_staff(request)


@workspace_required(permission="staff.edit")
@recent_verification_required
def update_staff(request, member_id):
    return user_management.update_staff(request, member_id)


@workspace_required(permission="staff.delete")
@recent_verification_required
def toggle_staff_access(request, member_id):
    return user_management.toggle_staff_access(request, member_id)


# =========================================================
# ADMINISTRATION
# =========================================================


@workspace_required(
    permission="staff.manage",
    require_outlet=False,
)
def permissions(request):
    return role_permissions.permissions_page(request)


@workspace_required(
    permission="staff.manage",
    require_outlet=False,
)
@recent_verification_required
def create_role(request):
    return role_permissions.create_role(request)


@workspace_required(
    permission="staff.manage",
    require_outlet=False,
)
@recent_verification_required
def save_role_permissions(request, role_id):
    return role_permissions.save_role_permissions(
        request,
        role_id,
    )


@workspace_required(
    permission="staff.manage",
    require_outlet=False,
)
@recent_verification_required
def delete_role(request, role_id):
    return role_permissions.delete_role(
        request,
        role_id,
    )



@workspace_required(permission="reports.view", allow_organisation_scope=True)
def reports(request):
    return render(
        request,
        "main/reports.html",
        {"page_name": "reports"},
    )


# =========================================================
# SETTINGS
# =========================================================

@workspace_required(require_outlet=False)
def organisation_settings(request):
    return organisation_settings_module.organisation_settings_page(request)


@workspace_required(require_outlet=True, allow_organisation_scope=True)
def store_settings(request):
    if organisation_scope_active(request, request.workspace_membership, request.workspace_outlets):
        if request.method != "GET":
            return HttpResponseForbidden("Select an outlet before changing its settings.")
        return render(request, "main/organisation-management.html", {
            "management_page": "outlets", "outlets": request.workspace_outlets,
        })
    return outlet_management_module.outlet_settings_page(request)


@workspace_required(require_outlet=False)
def add_outlet(request):
    return redirect("main:store-settings")


@workspace_required(
    permission="settings.manage",
    require_outlet=False,
)
def tax(request):
    return gst_management.gst_settings_page(request)


@workspace_required(
    permission="settings.manage",
    require_outlet=True,
    allow_organisation_scope=True,
)
def print_settings(request):
    return printing_module.print_settings_page(request)


@organisation_owner_required
@recent_verification_required
def payment_types(request):
    return payment_types_module.payment_types_page(request)


@workspace_required(permission="settings.manage", require_outlet=False, allow_organisation_scope=True)
@require_http_methods(["GET", "HEAD", "POST"])
def delivery(request):
    organisation = request.workspace_organisation
    if request.method == "POST":
        enabled = request.POST.get("enable_delivery") == "1"
        OrganisationPOSSettingsMaster.objects.update_or_create(
            organisation=organisation,
            defaults={"enable_delivery": enabled},
            create_defaults={
                "enable_delivery": enabled,
                "enable_dine_in": True,
                "enable_takeaway": True,
            },
        )
        messages.success(request, "Delivery settings saved.")
        return redirect("main:delivery")

    delivery_enabled = OrganisationPOSSettingsMaster.objects.filter(
        organisation=organisation, enable_delivery=True,
    ).exists()
    return render(request, "main/delivery.html", {
        "page_name": "delivery",
        "delivery_enabled": delivery_enabled,
    })


@workspace_required(permission="settings.manage", allow_organisation_scope=True)
def notifications(request):
    return render(
        request,
        "main/notifications.html",
        {"page_name": "notifications"},
    )
