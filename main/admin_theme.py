from datetime import timedelta

from django.contrib import admin
from django.core.paginator import Paginator
from django.templatetags.static import static
from django.db.models import Count, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone


# Labels are independent of the database model names shown elsewhere in Django.
NAVIGATION = (
    ("Manage", False, (
        ("OrganisationMaster", "Organisations", "apartment"),
        ("HotLeadMaster", "Hot leads", "contact_mail"),
        ("UserMaster", "User accounts", "person"),
    )),
    ("Platform settings", True, (
        ("PlatformSettingMaster", "Email settings", "mail"),
        ("PaymentGatewayMaster", "Payment gateways", "lock"),
        ("PlanMaster", "Billing plans", "credit_card"),
        ("PlatformCouponMaster", "Subscription coupons", "sell"),
        ("HsnSacMaster", "HSN / SAC catalogue", "category"),
        ("HsnSacTaxRateMaster", "GST rates", "price_change"),
        ("PermissionMaster", "Permission catalogue", "key"),
        ("Group", "Django admin groups", "admin_panel_settings"),
    )),
    ("Global registers", True, (
        ("LicenseMaster", "Licenses", "verified"),
        ("SubscriptionMaster", "Subscriptions", "event_repeat"),
        ("PlatformCouponRedemptionMaster", "Subscription coupon usage", "receipt"),
        ("OutletMaster", "Outlets", "storefront"),
        ("OrganisationMembershipMaster", "Memberships", "badge"),
        ("UserOutletAssignmentMaster", "Outlet access", "assignment_ind"),
        ("RoleMaster", "Roles", "shield_person"),
        ("RolePermissionMaster", "Permissions by role", "policy"),
        ("OrganisationPOSSettingsMaster", "Order types", "settings"),
        ("OutletPOSSettingsMaster", "Outlet order types", "store"),
        ("OrganisationPrintSettingsMaster", "Printing", "print"),
        ("OutletPrintSettingsMaster", "Outlet printing", "print"),
        ("GSTRegistrationMaster", "GST registrations", "description"),
        ("OutletGSTRegistrationMaster", "Outlet GST assignments", "assignment"),
        ("OrganisationGSTSettingsMaster", "GST settings", "percent"),
    )),
    ("Sales & payments", True, (
        ("OrderMaster", "Orders", "point_of_sale"),
        ("InvoiceMaster", "Invoices", "receipt_long"),
        ("OrderPaymentMaster", "Payments", "payments"),
        ("OrganisationPaymentTypeMaster", "Organisation payment methods", "account_balance_wallet"),
        ("PaymentConfirmation", "Provider confirmations", "verified"),
        ("PaymentRefund", "Provider refunds", "currency_exchange"),
        ("CustomerMaster", "Customers", "groups"),
        ("OrderItemMaster", "Order items", "list_alt"),
        ("InvoiceSequenceMaster", "Invoice sequences", "tag"),
    )),
    ("Inventory & offers", True, (
        ("MenuItemHsnSacVerificationMaster", "Item tax verifications", "fact_check"),
        ("InventoryStockBalanceMaster", "Stock balances", "inventory_2"),
        ("InventoryStockMovementMaster", "Stock movements", "swap_horiz"),
        ("CouponMaster", "Store coupons", "sell"),
        ("CouponCodeMaster", "Store coupon codes", "qr_code"),
        ("CouponRedemptionMaster", "Store coupon usage", "receipt"),
    )),
    ("Delivery logs", True, (
        ("NotificationMaster", "Notifications", "notifications"),
        ("EmailDelivery", "Email delivery", "mail"),
        ("ReceiptDispatch", "Receipt dispatches", "print"),
    )),
)


def available_models(app_list):
    return {
        model["object_name"]: model
        for app in app_list
        for model in app["models"]
        if model.get("admin_url") or model.get("add_url")
    }


def sidebar_navigation(request):
    view = getattr(request.resolver_match, "func", None)
    site = getattr(view, "admin_site", None) or getattr(
        getattr(view, "model_admin", None), "admin_site", admin.site,
    )
    models = available_models(site.get_app_list(request))
    groups = [{
        "title": "Platform",
        "items": [{
            "title": "Overview", "icon": "dashboard",
            "link": reverse("admin:index", current_app=site.name),
        }, {
            "title": "POS Logs", "icon": "receipt_long",
            "link": reverse("admin:pos_logs", current_app=site.name),
        }],
    }]
    for title, collapsible, definitions in NAVIGATION:
        items = []
        for name, label, icon in definitions:
            model = models.pop(name, None)
            if model and name == "PlatformSettingMaster":
                items.append({"title": "Trial settings", "icon": "timer",
                              "link": reverse("admin:minty_trial_settings", current_app=site.name)})
                items.append({"title": label, "icon": icon, "link": reverse(
                    "admin:main_platformsettingmaster_change", args=[1], current_app=site.name)})
            elif model:
                items.append({"title": label, "icon": icon, "link": model.get("admin_url") or model["add_url"]})
        if items:
            groups.append({"title": title, "collapsible": collapsible, "separator": True, "items": items})
    if models:
        groups.append({
            "title": "Other tools", "collapsible": True,
            "items": [
                {"title": model["name"], "icon": "settings", "link": model.get("admin_url") or model["add_url"]}
                for model in models.values()
            ],
        })
    return groups


def overview(request, context):
    if not request.user.is_superuser:
        return context

    from .models import HotLeadMaster, OrganisationMaster, OutletMaster, SubscriptionMaster

    now = timezone.now()
    current = SubscriptionMaster.objects.filter(
        organisation__is_active=True, starts_at__lte=now, ends_at__gt=now,
    )
    subscriptions = current.aggregate(
        active=Count("organisation_id", filter=Q(status=SubscriptionMaster.STATUS_ACTIVE), distinct=True),
        trials=Count("organisation_id", filter=Q(status=SubscriptionMaster.STATUS_TRIAL), distinct=True),
    )
    query = request.GET.get("q", "").strip()[:100]
    directory = OrganisationMaster.objects.only(
        "name", "organisation_id", "business_category", "is_active",
    )
    if query:
        directory = directory.filter(
            Q(name__icontains=query) | Q(organisation_id__icontains=query)
            | Q(email__icontains=query) | Q(phone_number__icontains=query)
        )
    state = request.GET.get("state", "")
    if state in ("active", "archived"):
        directory = directory.filter(is_active=state == "active")
    directory = directory.annotate(
        live_outlets=Subquery(
            OutletMaster.objects.filter(organisation_id=OuterRef("pk"), is_active=True)
            .order_by().values("organisation_id").annotate(n=Count("pk")).values("n")
        )
    )
    context.update(
        state=state, title="Platform overview", q=query,
        page=Paginator(directory.order_by("-created_at", "-pk"), 6).get_page(request.GET.get("page")),
    )
    context["platform_overview"] = {
        "metrics": (
            ("Active organisations", OrganisationMaster.objects.filter(is_active=True).count(), "apartment"),
            ("Active outlets", OutletMaster.objects.filter(is_active=True, organisation__is_active=True).count(), "storefront"),
            ("Active plans", subscriptions["active"], "credit_card"),
            ("Active trials", subscriptions["trials"], "timer"),
        ),
        "trials": list(
            current.filter(status=SubscriptionMaster.STATUS_TRIAL, ends_at__lte=now + timedelta(days=7))
            .select_related("organisation")
            .order_by("ends_at", "pk")[:6]
        ),
        "plans": Paginator(
            current.filter(status=SubscriptionMaster.STATUS_ACTIVE, ends_at__lte=now + timedelta(days=7))
            .select_related("organisation", "license")
            .only("ends_at", "organisation__name", "organisation__organisation_id", "license__plan_name")
            .order_by("ends_at", "pk"), 6,
        ).get_page(request.GET.get("plan_page")),
        "recent_hot_leads": list(HotLeadMaster.objects.only("name", "subject", "status", "created_at")[:5]),
    }
    return context


def minty_logo_url(request):
    return static("assets/img/minty-mark-48.png")


UNFOLD = {
    "SITE_TITLE": "Minty Platform Admin",
    "SITE_HEADER": "Minty",
    "SITE_SUBHEADER": "Platform administration",
    "SITE_ICON": minty_logo_url,
    "STYLES": [lambda request: static("assets/css/platform-admin.css")],
    "SITE_FAVICONS": [{"href": minty_logo_url, "rel": "icon", "type": "image/png"}],
    "BORDER_RADIUS": "10px",
    "COLORS": {
        "primary": {
            "50": "#f1f5f0", "100": "#e7eee8", "200": "#ccded0", "300": "#adc8b3",
            "400": "#84ab92", "500": "#59866d", "600": "#3c7055", "700": "#315b49",
            "800": "#21483b", "900": "#18392f", "950": "#11271f",
        },
    },
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": False,
        "navigation": sidebar_navigation,
    },
    "DASHBOARD_CALLBACK": "main.admin_theme.overview",
}
