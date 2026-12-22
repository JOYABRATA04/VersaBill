"""Organisation workspaces inside the existing superuser-only admin site."""
from dataclasses import dataclass
from urllib.parse import urlencode

from django import forms
from django.contrib.admin.widgets import AutocompleteSelect, AutocompleteSelectMultiple
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from unfold.admin import ModelAdmin

from . import models as m
from .access_control import get_valid_subscription
from .organisation_settings import organisation_limits
from .printing import PRINT_SETTING_FIELDS


@dataclass(frozen=True)
class Section:
    model: type
    title: str
    icon: str
    hint: str
    owner: str = "organisation"
    related: tuple = ()
    order: tuple = ("-pk",)


# Only these registrations can be reached through an organisation URL.
SECTIONS = {
    "profile": Section(m.OrganisationMaster, "Business profile", "business", "Contact details and access", "pk"),
    "outlets": Section(m.OutletMaster, "Outlets", "storefront", "Locations and local overrides",
                       related=("pos_settings", "print_settings"), order=("name", "pk")),
    "plans": Section(m.SubscriptionMaster, "Subscriptions", "event_repeat", "Plan and validity", related=("plan",)),
    "pos": Section(m.OrganisationPOSSettingsMaster, "Order types", "point_of_sale", "Dine in, takeaway and delivery"),
    "print": Section(m.OrganisationPrintSettingsMaster, "Receipt printing", "print", "Bill design, printer and KOT"),
    "tax": Section(m.OrganisationGSTSettingsMaster, "GST & pricing", "percent", "Billing mode and tax treatment"),
    "registrations": Section(m.GSTRegistrationMaster, "GST registrations", "description", "GSTIN and legal details"),
    "gst-links": Section(m.OutletGSTRegistrationMaster, "Outlet GST assignments", "assignment",
                         "Link registrations to outlets", related=("outlet", "gst_registration")),
    "methods": Section(m.OrganisationPaymentTypeMaster, "Payment methods", "account_balance_wallet",
                       "View configured methods", order=("display_order", "pk")),
    "members": Section(m.OrganisationMembershipMaster, "Members", "group", "Accounts and assigned roles",
                       related=("user", "role")),
    "roles": Section(m.RoleMaster, "Roles", "badge", "System and custom roles"),
    "rights": Section(m.RolePermissionMaster, "Role permissions", "policy", "Permissions by role",
                      "role__organisation", ("role", "permission")),
    "access": Section(m.UserOutletAssignmentMaster, "Outlet access", "assignment_ind", "Staff access by location",
                      "membership__organisation", ("membership__user", "outlet")),
    "coupons": Section(m.CouponMaster, "Store coupons", "sell", "Discounts and eligibility"),
    "codes": Section(m.CouponCodeMaster, "Coupon codes", "qr_code", "Codes for store coupons", related=("coupon",)),
    "customers": Section(m.CustomerMaster, "Customers", "contacts", "Customer directory"),
    "orders": Section(m.OrderMaster, "Orders", "point_of_sale", "Order history", related=("outlet",)),
    "invoices": Section(m.InvoiceMaster, "Invoices", "receipt_long", "Issued bills", "order__organisation", ("order",)),
    "payments": Section(m.OrderPaymentMaster, "Payments", "payments", "Recorded transactions",
                        "order__organisation", ("order",)),
    "outlet-pos": Section(m.OutletPOSSettingsMaster, "Outlet order types", "storefront",
                          "Inherit uses the business default. Delivery also requires the organisation to enable it.", "outlet__organisation"),
    "outlet-print": Section(m.OutletPrintSettingsMaster, "Outlet printing", "print",
                            "Leave overrides blank to use organisation defaults.", "outlet__organisation"),
}
GROUPS = (
    ("Business", ("profile", "outlets", "plans")),
    ("Billing defaults", ("pos", "print", "methods")),
    ("Tax & compliance", ("tax", "registrations", "gst-links")),
    ("Team & access", ("members", "access", "roles", "rights")),
    ("Offers & customers", ("coupons", "codes", "customers")),
    ("Sales records", ("orders", "invoices", "payments")),
)
DEFAULTS = {"pos": "pos_settings", "print": "print_settings", "tax": "gst_settings"}
OVERRIDES = {"outlet-pos": "pos_settings", "outlet-print": "print_settings"}

# Scope both the AJAX suggestions and the submitted ModelChoiceField.
CHOICES = {
    m.OutletMaster: ("name", "code"),
    m.RoleMaster: ("name", "code"),
    m.OrganisationMembershipMaster: ("display_name", "user__login_email", "user__username", "user__phone_number"),
    m.GSTRegistrationMaster: ("gstin", "legal_name"),
    m.CouponMaster: ("name",),
    m.MenuCategoryMaster: ("name",),
    m.MenuItemMaster: ("name",),
}


def choices_for(queryset, org):
    if queryset.model == m.OrganisationMembershipMaster:
        queryset = queryset.select_related("user")
    return queryset.filter(organisation=org).select_related("organisation")


class ScopedURL:
    def get_url(self):
        return self.lookup_url


class ScopedChoice(ScopedURL, AutocompleteSelect):
    pass


class ScopedMultiple(ScopedURL, AutocompleteSelectMultiple):
    pass


class ManagedAdmin(ModelAdmin):
    """Keep the registered admin's forms, validation, transactions and audit log."""

    def get_object(self, request, object_id, from_field=None):
        if hasattr(request, "minty_org"):
            return get_object_or_404(request.minty_objects, pk=object_id)
        return super().get_object(request, object_id, from_field)

    def get_inlines(self, request, obj):
        if hasattr(request, "minty_org"):
            # Coupon codes have their own scoped editor.
            return ()
        return super().get_inlines(request, obj)

    def get_changeform_initial_data(self, request):
        if not hasattr(request, "minty_org"):
            return super().get_changeform_initial_data(request)
        if self.model is m.OrganisationPOSSettingsMaster:
            # Match allowed_modes() while an organisation has no saved settings.
            return {"enable_dine_in": True, "enable_takeaway": True}
        return {}

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        org = getattr(request, "minty_org", None)
        if org is None:
            return form

        # Django builds a new form class for this request. Never store the
        # current organisation on a shared ModelAdmin or in a session.
        for name, field in form.base_fields.items():
            if name in ("enable_dine_in", "enable_takeaway", "enable_delivery"):
                field.label = {"enable_dine_in": "Dine in", "enable_takeaway": "Takeaway",
                               "enable_delivery": "Delivery"}[name]
            if isinstance(field, forms.NullBooleanField):
                field.widget.choices = (("unknown", "Inherit"), ("true", "Yes"), ("false", "No"))
            if not isinstance(field, forms.ModelChoiceField):
                continue
            model = field.queryset.model
            fixed = request.minty_fixed.get(name)
            if fixed is not None:
                field.queryset = field.queryset.filter(pk=fixed.pk)
                field.disabled = True
                field.initial = fixed.pk
                field.widget = forms.HiddenInput()
                continue

            # Keep related popups from switching to an unfiltered editor.
            field.widget = getattr(field.widget, "widget", field.widget)
            if model in CHOICES:
                multiple = isinstance(field, forms.ModelMultipleChoiceField)
                widget = ScopedMultiple if multiple else ScopedChoice
                field.widget = widget(self.model._meta.get_field(name), self.admin_site)
                field.widget.lookup_url = reverse("admin:minty_choices", args=[org.pk, model._meta.model_name])
                field.widget.is_required = field.required
                field.queryset = choices_for(field.queryset, org)
                if multiple:
                    field.help_text = ""
            elif name == "user" and model == m.UserMaster:
                # Accounts are global. Only a new membership may choose one.
                if obj:
                    field.disabled = True
                    field.queryset = field.queryset.filter(pk=obj.user_id)
                else:
                    field.help_text = "Search existing Minty accounts by email, phone or username."
        return form

    def response_add(self, request, obj, post_url_continue=None):
        if hasattr(request, "minty_org"):
            return self.workspace_saved(request)
        return super().response_add(request, obj, post_url_continue)

    def response_change(self, request, obj):
        if hasattr(request, "minty_org"):
            return self.workspace_saved(request)
        return super().response_change(request, obj)

    def workspace_saved(self, request):
        self.message_user(request, f"Saved changes for {request.minty_org.name}.")
        return HttpResponseRedirect(request.minty_back)


def workspace_urls(admin):
    wrap = admin.admin_site.admin_view
    root = "<int:org_id>/manage/"
    return [
        path(root, wrap(workspace), name="minty_organisation"),
        path(root + "lookup/<slug:target>/", wrap(lookup), name="minty_choices"),
        path(root + "<slug:key>/", wrap(workspace), name="minty_section"),
        path(root + "<slug:key>/add/", wrap(workspace), {"add": True}, name="minty_create"),
        path(root + "<slug:key>/<int:record>/", wrap(workspace), name="minty_record"),
    ]


def lookup(request, org_id, target):
    model = next((model for model in CHOICES if model._meta.model_name == target), None)
    if not model or not request.user.is_superuser:
        raise PermissionDenied
    org = get_object_or_404(m.OrganisationMaster, pk=org_id)
    qs = choices_for(model.objects.all(), org)
    term = request.GET.get("term", "").strip()[:100]
    if term:
        search = Q()
        for name in CHOICES[model]:
            search |= Q(**{f"{name}__icontains": term})
        qs = qs.filter(search)
    page = Paginator(qs.order_by("pk"), 20).get_page(request.GET.get("page"))
    return JsonResponse({"results": [{"id": str(obj.pk), "text": str(obj)} for obj in page],
                         "pagination": {"more": page.has_next()}})


def workspace(request, org_id, key=None, record=None, add=False):
    from django.contrib import admin

    site = admin.site
    request.current_app = site.name
    org_admin = site.get_model_admin(m.OrganisationMaster)
    if not request.user.is_superuser or not org_admin.has_view_permission(request):
        raise PermissionDenied
    orgs = org_admin.get_queryset(request)
    if not key:
        orgs = orgs.select_related(*DEFAULTS.values())
    org = get_object_or_404(orgs, pk=org_id)
    home = reverse("admin:minty_organisation", args=[org.pk])
    context = {"org": org, "home": home, "title": "Organisation settings"}

    if key:
        section = SECTIONS.get(key)
        if not section:
            raise Http404
        editor = site.get_model_admin(section.model)
        if not editor.has_view_or_change_permission(request):
            raise PermissionDenied
        qs = editor.get_queryset(request).filter(**{section.owner: org.pk})
        if key == "access":
            qs = qs.filter(outlet__organisation=org)
        context.update(section=section, title=section.title, key=key)
        if add or record is not None:
            return edit(request, editor, qs, record, context)
        if key == "profile" or key in DEFAULTS or key in OVERRIDES:
            raise Http404
        listing(request, editor, qs, context)
    else:
        current = get_valid_subscription(org)
        active_outlets = org.outlets.filter(is_active=True).count()
        context.update(
            groups=groups_for(org, current), current=current,
            active_outlets=active_outlets, limits=organisation_limits(current, active_outlets),
            active_members=org.memberships.filter(is_active=True).count(),
        )

    if request.method not in ("GET", "HEAD"):
        raise PermissionDenied
    return TemplateResponse(request, "admin/main/organisationmaster/workspace.html",
                            {**site.each_context(request), **context})


def groups_for(org, current):
    hints = {
        "pos": "Walk in · Dine in · Takeaway",
        "profile": org.email or org.phone_number or "Contact details and access",
        "plans": (f"{current.get_status_display()} · Ends {timezone.localtime(current.ends_at):%d %b %Y}"
                  if current else "No current plan"),
    }
    if hasattr(org, "pos_settings"):
        pos = org.pos_settings
        modes = ["Walk in"]
        if pos.enable_dine_in:
            modes.append("Dine in")
        if pos.enable_takeaway:
            modes.append("Takeaway")
        if pos.enable_delivery:
            modes.append("Delivery")
        hints["pos"] = " · ".join(modes)
    if hasattr(org, "print_settings"):
        printer = org.print_settings
        hints["print"] = f"{printer.paper_size} · {printer.get_print_method_display()}"
    if hasattr(org, "gst_settings"):
        tax = org.gst_settings
        hints["tax"] = f"{tax.get_default_billing_mode_display()} · {tax.get_price_mode_display()}"

    for title, keys in GROUPS:
        links = []
        for key in keys:
            section = SECTIONS[key]
            args = [org.pk, key]
            if key == "profile":
                url = reverse("admin:minty_record", args=[*args, org.pk])
            elif key in DEFAULTS:
                existing = getattr(org, DEFAULTS[key], None)
                url = (reverse("admin:minty_record", args=[*args, existing.pk]) if existing
                       else reverse("admin:minty_create", args=args))
            else:
                url = reverse("admin:minty_section", args=args)
            links.append((section, hints.get(key, section.hint), url))
        yield title, SECTIONS[keys[0]].icon, links


def listing(request, editor, qs, context):
    org, key, section = context["org"], context["key"], context["section"]
    query = request.GET.get("q", "").strip()[:100]
    if query and editor.get_search_fields(request):
        qs, duplicates = editor.get_search_results(request, qs, query)
        if duplicates:
            qs = qs.distinct()
    if section.related:
        qs = qs.select_related(*section.related)
    page = Paginator(qs.order_by(*section.order), 20).get_page(request.GET.get("page"))
    context.update(page=page, q=query, searchable=bool(editor.get_search_fields(request)),
                   readonly=not editor.has_change_permission(request))
    if key == "outlets":
        for outlet in page:
            pos = getattr(outlet, "pos_settings", None)
            printer = getattr(outlet, "print_settings", None)
            outlet.custom_pos = pos and any(value is not None for value in (
                pos.enable_dine_in, pos.enable_takeaway, pos.enable_delivery,
            ))
            outlet.custom_print = printer and (
                printer.logo or printer.remove_organisation_logo
                or any(getattr(printer, name) is not None for name in PRINT_SETTING_FIELDS)
            )
    if key == "plans":
        context["now"] = timezone.now()
        if not org.is_active:
            return
    if editor.has_add_permission(request):
        context["create_url"] = reverse("admin:minty_create", args=[org.pk, key])


def edit(request, editor, qs, record, context):
    org, key = context["org"], context["key"]
    if any(flag in data for data in (request.GET, request.POST)
           for flag in ("_saveasnew", "_to_field", "_popup", "action")):
        raise PermissionDenied
    back = context["home"]
    fixed = {"organisation": org}
    if key in DEFAULTS and record is None and qs.exists():
        if request.method == "POST":
            raise PermissionDenied
        return HttpResponseRedirect(back)
    if key == "profile":
        if record != org.pk:
            raise Http404
    elif key in OVERRIDES:
        # The URL identifies the outlet even when no override exists yet.
        outlet = get_object_or_404(org.outlets, pk=record)
        fixed["outlet"] = outlet
        context["outlet"] = outlet
        record = qs.filter(outlet=outlet).values_list("pk", flat=True).first()
        back = reverse("admin:minty_section", args=[org.pk, "outlets"])
    elif key not in DEFAULTS:
        back = reverse("admin:minty_section", args=[org.pk, key])

    if back != context["home"]:
        params = {k: request.GET[k][:100] for k in ("q", "page") if request.GET.get(k)}
        if params:
            back += "?" + urlencode(params)

    for name, parent in fixed.items():
        if name in request.POST and request.POST.getlist(name) != [str(parent.pk)]:
            raise PermissionDenied
    if request.method == "POST" and request.POST.get("workspace_record") != str(record or "new"):
        raise PermissionDenied

    request.minty_org = org
    request.minty_objects = qs
    request.minty_fixed = fixed
    request.minty_back = back
    context.update(back=back, workspace_record=record or "new", show_back_button=False)
    response = editor.changeform_view(request, str(record) if record is not None else None,
                                      extra_context=context)
    if isinstance(response, TemplateResponse):
        # Omit locked parent rows from the rendered fieldsets, while keeping
        # the validated fields on the form for uniqueness and model.clean().
        adminform = response.context_data["adminform"]
        visible = []
        for label, options in adminform.fieldsets:
            fields = tuple(name for name in options["fields"] if name not in fixed)
            if fields:
                visible.append((label, {**options, "fields": fields}))
        adminform.fieldsets = visible
        response.template_name = "admin/main/organisationmaster/editor.html"
    return response
