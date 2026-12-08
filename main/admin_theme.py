from datetime import timedelta

from django.contrib import admin
from django.templatetags.static import static
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone


# Labels are independent of the database model names shown elsewhere in Django.
NAVIGATION = (
    ("Businesses", False, (
        ("HotLeadMaster", "Hot leads", "contact_mail"),
        ("OrganisationMaster", "Organisations", "apartment"),
        ("OutletMaster", "Outlets", "storefront"),
        ("UserMaster", "User accounts", "person"),
        ("OrganisationMembershipMaster", "Organisation memberships", "badge"),
        ("UserOutletAssignmentMaster", "Outlet assignments", "assignment_ind"),
    )),
    ("Plans & subscriptions", False, (
        ("SubscriptionMaster", "Subscriptions", "event_repeat"),
        ("PlanMaster", "Billing plans", "credit_card"),
        ("PlatformCouponMaster", "Subscription coupons", "sell"),
        ("PlatformCouponRedemptionMaster", "Subscription coupon usage", "receipt"),
    )),
    ("POS & payments", True, (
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
    ("Tax & compliance", True, (
        ("GSTRegistrationMaster", "GST registrations", "description"),
        ("OutletGSTRegistrationMaster", "Outlet GST assignments", "assignment"),
        ("OrganisationGSTSettingsMaster", "Organisation GST settings", "percent"),
        ("HsnSacMaster", "HSN / SAC catalogue", "category"),
        ("HsnSacTaxRateMaster", "GST rates", "price_change"),
        ("MenuItemHsnSacVerificationMaster", "Item tax verifications", "fact_check"),
    )),
    ("Inventory & store offers", True, (
        ("InventoryStockBalanceMaster", "Stock balances", "inventory_2"),
        ("InventoryStockMovementMaster", "Stock movements", "swap_horiz"),
        ("CouponMaster", "Store coupons", "sell"),
        ("CouponCodeMaster", "Store coupon codes", "qr_code"),
        ("CouponRedemptionMaster", "Store coupon usage", "receipt"),
    )),
    ("Access control", True, (
        ("RoleMaster", "Organisation roles", "shield_person"),
        ("PermissionMaster", "Permission catalogue", "key"),
        ("RolePermissionMaster", "Permissions by role", "policy"),
        ("Group", "Django admin groups", "admin_panel_settings"),
    )),
    ("Platform settings", True, (
        ("PlatformSettingMaster", "Platform settings", "tune"),
        ("SmsProviderMaster", "SMS provider", "sms"),
        ("PaymentGatewayMaster", "Payment gateway credentials", "lock"),
        ("NotificationMaster", "Notifications", "notifications"),
        ("OrganisationPOSSettingsMaster", "Organisation POS settings", "settings"),
        ("OutletPOSSettingsMaster", "Outlet POS settings", "store"),
        ("OrganisationPrintSettingsMaster", "Organisation print settings", "print"),
        ("OutletPrintSettingsMaster", "Outlet print settings", "print"),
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
        }],
    }]
    for title, collapsible, definitions in NAVIGATION:
        items = []
        for name, label, icon in definitions:
            model = models.pop(name, None)
            if model:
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
    models = available_models(context["app_list"])
    shortcuts = (
        ("HotLeadMaster", "Hot leads", "contact_mail"),
        ("OrganisationMaster", "Organisations", "apartment"),
        ("SubscriptionMaster", "Subscriptions", "event_repeat"),
        ("OrderMaster", "Orders", "point_of_sale"),
        ("OrderPaymentMaster", "Payments", "payments"),
    )
    links = [
        (label, icon, model["admin_url"])
        for name, label, icon in shortcuts
        if (model := models.get(name)) and model.get("admin_url")
    ]
    context["platform_overview"] = {
        "metrics": (
            ("Active organisations", OrganisationMaster.objects.filter(is_active=True).count(), "apartment"),
            ("Active outlets", OutletMaster.objects.filter(is_active=True, organisation__is_active=True).count(), "storefront"),
            ("Organisations with active plans", subscriptions["active"], "credit_card"),
            ("Organisations on trial", subscriptions["trials"], "timer"),
        ),
        "trials": list(
            current.filter(status=SubscriptionMaster.STATUS_TRIAL, ends_at__lte=now + timedelta(days=7))
            .select_related("organisation")
            .order_by("ends_at", "pk")[:6]
        ),
        "recent_hot_leads": list(HotLeadMaster.objects.only("name", "subject", "status", "created_at")[:5]),
        "links": links,
        "missing_shortcuts": len(links) < len(shortcuts),
    }
    return context


def minty_logo_url(request):
    return static("assets/img/minty-bg-remove.png")


UNFOLD = {
    "SITE_TITLE": "Minty Platform Admin",
    "SITE_HEADER": "Minty",
    "SITE_SUBHEADER": "Platform administration",
    "SITE_LOGO": minty_logo_url,
    "STYLES": [lambda request: static("assets/css/platform-admin.css")],
    "SITE_FAVICONS": [{"href": minty_logo_url, "rel": "icon", "type": "image/jpeg"}],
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
