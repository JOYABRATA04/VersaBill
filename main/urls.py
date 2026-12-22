from . import customer_management, workspace
from . import dashboard_reporting
from . import pos_drafts, pos_checkout, pos_invoices

from django.urls import path
from django.conf import settings
from django.conf.urls.static import static
from . import views, restaurant_operations as restaurant
from . import auth as auth_views
from .authenticator import authenticator
from . import inventory_management
from . import item_management
from . import pos as pos_module
from . import invoice_management
from . import payment_management
from . import report_management
from .pos_upi import upi_qr
from .payment_confirmation import settlement_webhook

app_name = "main"


urlpatterns = [
    path("payments/settlement/<slug:merchant>/", settlement_webhook, name="payment_settlement"),
    path('restaurant/table-picker/', restaurant.table_picker, name='restaurant_table_picker'),
    path('restaurant/table-save/', restaurant.table_save, name='restaurant_table_save'),
    path('restaurant/kot/<int:pk>/advance/', restaurant.advance, name='restaurant_advance'),
    path('restaurant/kot/<int:pk>/print/', restaurant.kot_print, name='restaurant_kot_print'),


    # =====================================================
    # AUTHENTICATION
    # =====================================================

    path("auth/", views.auth, name="auth"),
    path("auth/authenticator/", authenticator, name="authenticator"),

    path(
        "logout/",
        auth_views.logout_view,
        name="logout",
    ),

    path(
        "auth/otp/request/",
        auth_views.request_otp,
        name="request_otp",
    ),

    path(
        "auth/otp/verify/",
        auth_views.verify_otp,
        name="verify_otp",
    ),

    path(
        "auth/organisation/setup/",
        auth_views.complete_organisation_setup,
        name="complete_organisation_setup",
    ),

    # =====================================================
    # DASHBOARD & OUTLET
    # =====================================================

    path(
        "dashboard/",
        dashboard_reporting.dashboard,
        name="dashboard",
    ),

    path(
        "switch-outlet/",
        views.switch_outlet,
        name="switch_outlet",
    ),

    # =====================================================
    # POS & OPERATIONS
    # =====================================================

    path("pos/", views.pos, name="pos"),
    path("pos/quote/", pos_module.quote, name="pos_quote"),
    path("pos/checkout/", pos_checkout.checkout, name="pos_checkout"),
    path("pos/checkout/status/", pos_checkout.checkout_status, name="pos_checkout_status"),
    path("pos/printer-test/", pos_invoices.printer_test, name="pos_printer_test"),
    path("pos/completed/", pos_checkout.completed, name="pos_completed"),
    path("pos/receipt/<uuid:order_id>/", pos_invoices.receipt_page, name="pos_receipt"),
    path("pos/customers/", pos_drafts.customers, name="pos_customers"),
    path("pos/customers/create/", pos_drafts.create_customer, name="pos_create_customer"),
    path("pos/drafts/", pos_drafts.drafts, name="pos_drafts"),
    path("pos/drafts/save/", pos_drafts.save_draft, name="pos_save_draft"),
    path("pos/drafts/recover/", pos_drafts.recover, name="pos_recover"),
    path("pos/drafts/cancel/", pos_drafts.cancel_draft, name="pos_cancel_draft"),
    path("pos/products/", pos_module.products, name="pos_products"),
    path("pos/products/identifiers/", pos_module.product_identifiers, name="pos_product_identifiers"),

    path("orders/", restaurant.orders, name="orders"),
    path("orders/<uuid:order_id>/", restaurant.order_detail, name="order_detail"),

    path("kitchen/", restaurant.kitchen, name="kitchen"),

    path(
        "reservation/",
        views.reservation,
        name="reservation",
    ),

    # =====================================================
    # PRODUCTS & MENU
    # =====================================================

    path(
        "categories/",
        views.categories,
        name="categories",
    ),

    
    path("items/", item_management.items_page, name="items"),
    path("items/search-images/", item_management.search_item_images, name="search_item_images"),
    path("items/create/", item_management.create_item, name="create_item"),
    path("items/<int:item_id>/toggle/", item_management.toggle_item_status, name="toggle_item_status"),
    # HSN/SAC catalogue search
    path(
        "items/search-hsn-sac/",
        item_management.search_hsn_sac,
        name="search_hsn_sac",
    ),
    path(
        "items/<int:item_id>/edit/",
        item_management.edit_item,
        name="edit_item",
    ),

    # Inventory
    path(
        "inventory/",
        inventory_management.inventory_page,
        name="inventory",
    ),

    path(
        "inventory/action/",
        inventory_management.inventory_action,
        name="inventory_action",
    ),

    path("addons/", views.addons, name="addons"),

    path("coupons/", views.coupons, name="coupons"),
    path("coupons/create/", views.create_coupon, name="create_coupon"),
    path("coupons/<int:coupon_id>/toggle/", views.toggle_coupon, name="toggle_coupon"),
    path("coupons/<int:coupon_id>/edit/", views.edit_coupon, name="edit_coupon",),

    # =====================================================
    # CUSTOMERS & BILLING
    # =====================================================

    path("tables/", restaurant.tables, name="tables"),

    path(
        "customers/",
        customer_management.customers,
        name="customers",
    ),

    path("invoices/", invoice_management.invoices, name="invoices"),
    path("invoices/<int:invoice_id>/print/", invoice_management.invoice_print, name="invoice_print"),

    path(
        "payments/",
        payment_management.payments,
        name="payments",
    ),

    # =====================================================
    # USER MANAGEMENT
    # =====================================================

    path("users/", views.users, name="users"),

    path(
        "users/create/",
        views.create_staff,
        name="create_staff",
    ),

    path(
        "users/<int:member_id>/update/",
        views.update_staff,
        name="update_staff",
    ),

    path(
        "users/<int:member_id>/access/",
        views.toggle_staff_access,
        name="toggle_staff_access",
    ),

    # =====================================================
    # ADMINISTRATION
    # =====================================================

    path("permissions/", views.permissions, name="permissions"),

    path(
        "permissions/roles/create/",
        views.create_role,
        name="create_role",
    ),

    path(
        "permissions/roles/<int:role_id>/save/",
        views.save_role_permissions,
        name="save_role_permissions",
    ),

    path(
        "permissions/roles/<int:role_id>/delete/",
        views.delete_role,
        name="delete_role",
    ),

    path(
        "reports/",
        report_management.reports,
        name="reports",
    ),

    # =====================================================
    # SETTINGS
    # =====================================================

    path(
        "store-settings/",
        views.store_settings,
        name="store-settings",
    ),

    path("tax/", views.tax, name="tax"),

    path(
        "print-settings/",
        views.print_settings,
        name="print-settings",
    ),

    path(
        "payment-types/",
        views.payment_types,
        name="payment-types",
    ),
    path("pos/upi-qr/", upi_qr, name="pos_upi_qr"),

    path("delivery/", views.delivery, name="delivery"),

    path("notifications/feed/", workspace.notification_feed, name="notification_feed"),
    path(
        "notifications/",
        views.notifications,
        name="notifications",
    ),
    
    path(
    "organisation-settings/",
    views.organisation_settings,
    name="organisation-settings",
    ),

    path(
        "outlets/create/",
        views.add_outlet,
        name="add-outlet",
    ),
]


if settings.DEBUG:
    urlpatterns += static(
        settings.MEDIA_URL,
        document_root=settings.MEDIA_ROOT,
    )
