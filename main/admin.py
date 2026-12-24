
import json
import re
from datetime import timedelta

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.admin import GroupAdmin as DjangoGroupAdmin, UserAdmin as DjangoUserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.contrib.admin.sites import AlreadyRegistered
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.forms.widgets import Script
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget
from unfold.admin import ModelAdmin, TabularInline
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from .access_control import get_valid_subscription, outlet_limit_reached
from .admin_organisation import ManagedAdmin, workspace_urls
from .crypto import encrypt_secret
from .email_identity import check_organisation_email
from .organisation_settings import BusinessProfileForm

from main.models import (
    UserMaster,
    OrganisationMaster,
    OutletMaster,
    PermissionMaster,
    RoleMaster,
    RolePermissionMaster,
    OrganisationMembershipMaster,
    UserOutletAssignmentMaster,
    PlatformSettingMaster,
    HotLeadMaster,
    EmailDelivery,
    ReceiptDispatch,
    LicenseMaster,
    PlanMaster,
    SubscriptionMaster,
    PlatformCouponMaster,
    PlatformCouponRedemptionMaster,
    CouponMaster,
    CouponCodeMaster,
    CouponRedemptionMaster,
    NotificationMaster,
    PaymentGatewayMaster,
    GSTRegistrationMaster,
    OutletGSTRegistrationMaster,
    OrganisationGSTSettingsMaster,
    HsnSacMaster,
    HsnSacTaxRateMaster,
    OrganisationPrintSettingsMaster,
    OutletPrintSettingsMaster,
    MenuItemHsnSacVerificationMaster,
    InventoryStockBalanceMaster,
    InventoryStockMovementMaster,
)


# =========================================================
# SUPERUSER-ONLY ADMIN BASE
# =========================================================


class SuperuserOnlyAdminMixin:
    """
    Restricts access to central Minty configuration
    to Django superusers.
    """

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


# =========================================================
# USER ADMIN
# =========================================================

@admin.register(UserMaster)
class UserMasterAdmin(DjangoUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm

    readonly_fields = ("login_email",)

    list_filter = ("is_active", "is_staff", "is_superuser")

    list_display = (
        "username",
        "login_email",
        "phone_number",
        "email",
        "is_active",
        "is_staff",
    )

    search_fields = (
        "username",
        "login_email",
        "phone_number",
        "email",
    )

    fieldsets = DjangoUserAdmin.fieldsets + (
        ("Minty account", {
            "fields": ("login_email", "phone_number")
        }),
    )

    add_fieldsets = DjangoUserAdmin.add_fieldsets + (
        ("Minty account", {
            "fields": ("phone_number",)
        }),
    )


# =========================================================
# PAYMENT GATEWAY ADMIN
# =========================================================

class PaymentGatewayForm(forms.ModelForm):

    credentials_json = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text=(
            "Enter gateway credentials as JSON. "
            "Leave blank to retain existing credentials."
        ),
    )

    class Meta:
        model = PaymentGatewayMaster
        fields = (
            "provider_name",
            "environment",
            "is_enabled",
        )

    def clean_credentials_json(self):
        raw = self.cleaned_data.get("credentials_json", "").strip()

        if raw:
            try:
                json.loads(raw)
            except json.JSONDecodeError:
                raise forms.ValidationError(
                    "Enter valid JSON credentials."
                )

        return raw

    def save(self, commit=True):
        obj = super().save(commit=False)

        raw = self.cleaned_data.get(
            "credentials_json",
            "",
        ).strip()

        if raw:
            parsed = json.loads(raw)

            obj.credentials_encrypted = encrypt_secret(
                json.dumps(parsed)
            )

        if commit:
            obj.save()

        return obj


@admin.register(PaymentGatewayMaster)
class PaymentGatewayAdmin(
    SuperuserOnlyAdminMixin,
    ModelAdmin,
):

    form = PaymentGatewayForm

    list_display = (
        "provider_name",
        "environment",
        "is_enabled",
        "updated_at",
    )

    readonly_fields = ("updated_at",)


# =========================================================
# PLATFORM SETTINGS
# =========================================================

@admin.register(PlatformSettingMaster)
class PlatformSettingAdmin(
    SuperuserOnlyAdminMixin,
    ModelAdmin,
):

    readonly_fields = ("updated_at",)

    def get_urls(self):
        return [path("trial/", self.admin_site.admin_view(self.trial_view),
                     name="minty_trial_settings")] + super().get_urls()

    def trial_view(self, request):
        request.minty_trial = True
        return self.change_view(request, "1")

    def changelist_view(self, request, extra_context=None):
        return redirect("admin:main_platformsettingmaster_change", 1)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if str(object_id) != "1" or not request.user.is_superuser:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied
        title = "Trial settings" if getattr(request, "minty_trial", False) else "Email settings"
        return super().change_view(request, object_id, form_url, {"title": title})

    def get_object(self, request, object_id, from_field=None):
        if str(object_id) == "1" and request.user.is_superuser and not from_field:
            return PlatformSettingMaster.get_settings()
        return super().get_object(request, object_id, from_field)

    def response_change(self, request, obj):
        messages.success(request, "Settings saved.")
        return redirect(request.path)

    def get_fieldsets(self, request, obj=None):
        if getattr(request, "minty_trial", False):
            return (("Full-access trial", {
                "description": "Applies to new organisations only. Existing trial and paid licenses keep their expiry dates.",
                "fields": ("trial_days", "updated_at"),
            }),)
        return self.fieldsets

    def save_model(self, request, obj, form, change):
        # Two admins may edit separate settings pages at the same time.
        if form.changed_data:
            obj.save(update_fields=[*form.changed_data, "updated_at"])

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "trial_days" in form.base_fields:
            form.base_fields["trial_days"] = forms.IntegerField(
                label="Trial duration in days", min_value=1, max_value=3650,
                widget=form.base_fields["trial_days"].widget,
            )
        return form

    fieldsets = (
        ("Plan activation confirmation", {
            "description": (
                "Sent to the organisation email when a paid term starts. Minty adds the plan details automatically. "
                "Use ${organisation_name}, ${organisation_id}, ${plan_name}, ${start_date}, ${expiry_date} or ${amount_paid}. "
                "Disabling pauses pending messages and skips newly issued licenses."
            ),
            "fields": ("activation_email_enabled", "activation_email_subject", "activation_email_body"),
        }),
        (
            "Plan expiry reminder",
            {
                "description": (
                    "Sent daily at noon from 3 days before expiry through the last day for both trial and paid plans. "
                    "Available placeholders: ${organisation_name}, ${organisation_id}, ${plan_name}, "
                    "${expiry_date}, ${expiry_timeframe}, ${days_left}."
                ),
                "fields": ("expiry_reminder_enabled", "expiry_reminder_subject", "expiry_reminder_body"),
            },
        ),
        (
            "Subscription expired email",
            {
                "description": (
                    "Sent once after a trial or paid plan expires without an active renewal. "
                    "Available placeholders: ${organisation_name}, ${organisation_id}, ${plan_name}, ${expiry_date}."
                ),
                "fields": (
                    "subscription_expired_email_enabled",
                    "subscription_expired_email_subject",
                    "subscription_expired_email_body",
                ),
            },
        ),
        (
            "Welcome email",
            {
                "description": "Available placeholders: ${organisation_name}, ${organisation_id}.",
                "fields": ("welcome_email_enabled", "welcome_email_subject", "welcome_email_body"),
            },
        ),
        (
            "Member welcome email",
            {
                "description": (
                    "Sent to newly invited organisation members. Enter plain text. "
                    "Available placeholders: ${member_name}, ${organisation_name}, "
                    "${organisation_id}, ${role_name}, ${member_email}. "
                    "Minty adds the invitation details and sign-in steps automatically. "
                    "Turning this off pauses queued emails and skips new invitations while disabled."
                ),
                "fields": (
                    "member_welcome_email_enabled",
                    "member_welcome_email_subject",
                    "member_welcome_email_body",
                ),
            },
        ),
        (
            "Hot lead confirmation",
            {
                "description": (
                    "Sent to the visitor after a contact enquiry. Enter plain text. "
                    "Available placeholders: ${lead_reference}, ${enquiry_type}, ${business_type}. "
                    "Turning this off pauses queued confirmations. Enquiries received while off are saved without an email."
                ),
                "fields": (
                    "hot_lead_confirmation_enabled",
                    "hot_lead_confirmation_subject",
                    "hot_lead_confirmation_body",
                ),
            },
        ),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(HotLeadMaster)
class HotLeadAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
    list_display = ("reference", "name", "email", "subject", "status", "confirmation_status", "created_at")
    list_filter = ("status", "confirmation_status", "subject", "business", "created_at")
    search_fields = ("reference__iexact", "name", "email", "phone", "message")
    date_hierarchy = None
    readonly_fields = (
        "reference", "name", "email", "phone", "business", "subject", "message", "consent",
        "created_at", "confirmation_status", "confirmation_attempts", "confirmation_sent_at",
    )
    fieldsets = (
        ("Enquiry", {"fields": (
            "reference", "created_at", "status", "name", "email", "phone",
            "business", "subject", "message", "consent",
        )}),
        ("Confirmation email", {"fields": (
            "confirmation_status", "confirmation_attempts", "confirmation_sent_at",
        )}),
    )

    def get_search_results(self, request, queryset, search_term):
        results, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        legacy = re.fullmatch(r"MK-([0-9]{6,19})", search_term.strip(), re.IGNORECASE)
        if legacy:
            results |= queryset.filter(pk=int(legacy[1]))
        return results, may_have_duplicates

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        # An admin status edit may overlap with a worker updating delivery.
        obj.save(update_fields=["status"])


# =========================================================
# ORGANISATION ADMIN
# =========================================================

class OrganisationAdminForm(BusinessProfileForm):
    category_widget = UnfoldAdminSelectWidget()

    class Meta:
        model = OrganisationMaster
        fields = "__all__"


@admin.register(OrganisationMaster)
class OrganisationAdmin(SuperuserOnlyAdminMixin, ManagedAdmin):
    form = OrganisationAdminForm
    actions = ("archive_selected_organisations",)
    list_per_page = 25
    list_display_links = ("organisation_id",)
    fieldsets = (
        ("Business profile", {"fields": ("name", "organisation_id", "business_category")}),
        ("Contact details", {"fields": (("phone_number", "email"), "website", "address")}),
        ("Workspace access", {
            "fields": ("is_active",),
            "description": "Turning off access archives this organisation and keeps its records. Turn it on to restore access.",
        }),
    )

    def get_urls(self):
        return workspace_urls(self) + super().get_urls()

    @admin.display(description="Organisation", ordering="name")
    def manage_organisation(self, obj):
        return format_html(
            '<a class="vb-manage" href="{}">{} <span class="material-symbols-outlined" aria-hidden="true">arrow_forward</span></a>',
            reverse("admin:minty_organisation", args=[obj.pk]), obj.name,
        )

    list_display = (
        "manage_organisation",
        "organisation_id",
        "business_category",
        "is_active",
        "created_at",
    )

    search_fields = (
        "name",
        "organisation_id",
        "email",
    )

    list_filter = (
        "is_active",
        "business_category",
    )

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(permissions=["change"], description="Archive selected organisations")
    def archive_selected_organisations(self, request, queryset):
        active = queryset.filter(is_active=True).order_by("pk")
        if request.POST.get("confirm_archive") != "yes":
            request.current_app = self.admin_site.name
            return TemplateResponse(
                request,
                "admin/main/organisationmaster/archive_confirmation.html",
                {
                    **self.admin_site.each_context(request),
                    "title": "Archive organisations",
                    "organisations": active,
                    "action_checkbox_name": ACTION_CHECKBOX_NAME,
                    "cancel_url": reverse("admin:main_organisationmaster_changelist"),
                },
            )

        with transaction.atomic(using=active.db):
            organisations = list(active.select_for_update())
            for organisation in organisations:
                organisation.is_active = False
                organisation.save(update_fields=["is_active"], using=active.db)
                self.log_change(request, organisation, "Archived organisation")

        self.message_user(request, f"Archived {len(organisations)} organisation(s).", messages.SUCCESS)

    def save_model(self, request, obj, form, change):
        if not change and obj.email and PlatformSettingMaster.get_settings().welcome_email_enabled:
            obj.pending_welcome_email = obj.email
        super().save_model(request, obj, form, change)


# =========================================================
# OUTLET ADMIN
# =========================================================

class OutletAdminForm(forms.ModelForm):

    class Meta:
        model = OutletMaster
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()

        organisation = cleaned_data.get("organisation")
        if organisation and cleaned_data.get("is_active") and (
            not self.instance.pk or not self.instance.is_active or self.instance.organisation_id != organisation.pk
        ) and outlet_limit_reached(organisation):
            raise ValidationError("The current or scheduled plan has no available outlet slots.")
        registration = cleaned_data.get(
            "default_gst_registration"
        )

        if registration and organisation:
            if registration.organisation_id != organisation.pk:
                raise ValidationError(
                    "The default GST registration must belong "
                    "to the selected organisation."
                )

            if registration.status != GSTRegistrationMaster.STATUS_ACTIVE:
                raise ValidationError(
                    "Only an active GST registration can be selected "
                    "as the default."
                )

            # When editing an existing outlet, its default
            # registration must already be actively assigned.
            if self.instance.pk:
                assigned = OutletGSTRegistrationMaster.objects.filter(
                    outlet=self.instance,
                    gst_registration=registration,
                    is_active=True,
                ).exists()

                if not assigned:
                    raise ValidationError(
                        "Assign this GST registration to the outlet "
                        "before setting it as the default."
                    )

        return cleaned_data


@admin.register(OutletMaster)
class OutletAdmin(ManagedAdmin):

    form = OutletAdminForm

    list_display = (
        "name",
        "organisation",
        "default_gst_registration",
        "is_active",
    )

    list_filter = (
        "organisation",
        "is_active",
    )

    search_fields = (
        "name",
        "code",
        "organisation__organisation_id",
    )

    autocomplete_fields = (
        "organisation",
        "default_gst_registration",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organisation",
            "default_gst_registration",
        )


# =========================================================
# ROLE AND PERMISSION ADMIN
# =========================================================

class RoleAdminForm(forms.ModelForm):
    class Meta:
        model = RoleMaster
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if self.instance.pk and "owner" in (self.instance.code, data.get("code")):
            if {"code", "organisation"}.intersection(self.changed_data):
                raise ValidationError("Assign ownership through Members. The owner role cannot be moved or renamed.")
        return data


@admin.register(RoleMaster)
class RoleAdmin(ManagedAdmin):
    form = RoleAdminForm
    search_fields = ("name", "code")

    list_display = (
        "name",
        "code",
        "organisation",
        "is_system",
    )

    list_filter = (
        "organisation",
        "is_system",
    )


@admin.register(PermissionMaster)
class PermissionAdmin(ModelAdmin):

    list_display = (
        "name",
        "code",
        "module",
    )

    search_fields = (
        "name",
        "code",
        "module",
    )


@admin.register(RolePermissionMaster)
class RolePermissionAdmin(ManagedAdmin):
    search_fields = ("role__name", "permission__name", "permission__code")

    list_display = (
        "role",
        "permission",
    )

    list_filter = (
        "role__organisation",
    )


class MembershipAdminForm(forms.ModelForm):
    class Meta:
        model = OrganisationMembershipMaster
        fields = "__all__"

    def clean(self):
        data = super().clean()
        user, role, org = (data.get(key) for key in ("user", "role", "organisation"))
        if not (org and user and role and role.code == "owner" and role.organisation_id == org.pk):
            return data
        if self.instance.pk and not {"user", "organisation", "role"}.intersection(self.changed_data):
            if not data.get("is_active") or "is_active" not in self.changed_data:
                return data
        account = UserMaster.objects.select_for_update().only("login_email").get(pk=user.pk)
        if account.organisation_memberships.filter(role__code="owner").exclude(organisation=org).exists():
            raise ValidationError("This account already owns another organisation. Choose a different owner.")
        if account.login_email:
            check_organisation_email(account.login_email, org.pk)
        return data


@admin.register(OrganisationMembershipMaster)
class MembershipAdmin(ManagedAdmin):
    form = MembershipAdminForm
    autocomplete_fields = ("user",)
    list_select_related = ("organisation", "user", "role__organisation")

    list_display = (
        "user",
        "organisation",
        "role",
        "is_active",
    )

    list_filter = (
        "organisation",
        "role",
        "is_active",
    )

    search_fields = (
        "user__phone_number", "user__login_email", "user__username", "display_name",
        "organisation__organisation_id",
    )


@admin.register(UserOutletAssignmentMaster)
class OutletAssignmentAdmin(ManagedAdmin):
    search_fields = ("membership__display_name", "membership__user__login_email", "outlet__name")
    list_select_related = ("membership__user", "membership__organisation", "outlet__organisation")

    list_display = (
        "membership",
        "outlet",
        "assigned_at",
    )

    list_filter = (
        "outlet__organisation",
        "is_active",
    )


# =========================================================
# PLAN AND SUBSCRIPTION ADMIN
# =========================================================

@admin.register(LicenseMaster)
class LicenseAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
    list_display = ("id", "business", "plan_name", "source", "issued_at", "expiry", "valid_now",
                    "amount_paid", "confirmed_by")
    list_filter = ("source",)
    list_select_related = ("subscription__organisation", "confirmed_by")
    search_fields = ("subscription__organisation__name", "subscription__organisation__organisation_id",
                     "=payment_reference")
    list_per_page = 25
    show_full_result_count = False
    readonly_fields = ("business", "expiry", "valid_now")

    @admin.display(description="Organisation")
    def business(self, obj):
        return obj.subscription.organisation

    @admin.display(description="Expires", ordering="subscription__ends_at")
    def expiry(self, obj):
        return obj.expires_at

    @admin.display(boolean=True, description="Valid now")
    def valid_now(self, obj):
        return obj.is_valid

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PlanForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        if data.get("is_active") and not data.get("price"):
            self.add_error("price", "Set a positive price before enabling a paid plan.")
        return data

    class Meta:
        model = PlanMaster
        fields = "__all__"

    def clean_billing_days(self):
        days = self.cleaned_data["billing_days"]
        if days < 1:
            raise ValidationError("Enter at least one billing day.")
        return days


@admin.register(PlanMaster)
class PlanAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
    form = PlanForm
    fieldsets = (
        ("Billing", {"fields": ("name", "code", "description", "price", "billing_days", "is_active"),
                     "description": "Price in INR for the full billing period. Changes apply to future licenses only."}),
        ("Organisation limits", {"fields": PlanMaster.LIMITS,
                                 "description": "Zero means unlimited. Daily usage resets at midnight in Asia/Kolkata."}),
        ("Included features", {"fields": PlanMaster.FEATURES,
                                "description": "Workspace permissions still apply. Stock checks continue for tracked products."}),
    )

    @admin.display(description="Organisation")
    def activate(self, plan):
        if not plan.is_active or not plan.billing_days or plan.price <= 0:
            return "Unavailable"
        return format_html('<a class="vb-manage" href="{}?plan={}">Activate plan</a>',
                           reverse("admin:main_subscriptionmaster_add"), plan.pk)

    list_display = (
        "name",
        "code",
        "price",
        "billing_days",
        "is_active",
        "activate",
    )


class PlanSelect(UnfoldAdminSelectWidget):
    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if hasattr(value, "instance"):
            option["attrs"]["data-days"] = value.instance.billing_days
        return option


class SubscriptionForm(forms.ModelForm):
    amount_paid = forms.DecimalField(max_digits=10, decimal_places=2, label="Amount collected (INR)",
                                     widget=UnfoldAdminTextInputWidget(attrs={"inputmode": "decimal"}))
    payment_reference = forms.RegexField(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}$", max_length=100,
                                         widget=UnfoldAdminTextInputWidget(),
                                         help_text="Confirm collection first. Enter a unique receipt or transaction ID. Never enter card details.")

    plan = forms.ModelChoiceField(PlanMaster.objects.none(), widget=PlanSelect,
                                  required=False, empty_label="Choose a billing plan")

    class Meta:
        model = SubscriptionMaster
        fields = ("organisation", "plan", "starts_at", "ends_at", "status")

    class Media:
        js = (Script("assets/js/app.js", defer=True, **{"data-minty-plan": "1"}),)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        new = self.instance._state.adding
        plan = self.fields["plan"]
        available = Q(is_active=True, billing_days__gt=0, price__gt=0)
        if not new:
            available |= Q(pk=self.instance.plan_id)
            self.fields["organisation"].disabled = True
        plan.queryset = PlanMaster.objects.filter(available).order_by("name", "pk")
        plan.label_from_instance = lambda p: f"{p.name} · {p.billing_days} days · {p.price:,.2f}"
        if new:
            self.initial.setdefault("starts_at", timezone.now().replace(microsecond=0))
            plan.required = True
            self.instance.status = SubscriptionMaster.STATUS_ACTIVE
        else:
            self.fields.pop("payment_reference", None)
            self.fields.pop("amount_paid", None)
            plan.disabled = True
        for name, label in (("starts_at", "Start"), ("ends_at", "End")):
            self.fields[name] = forms.DateTimeField(
                label=f"{label} ({timezone.get_current_timezone_name()})",
                widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M:%S", attrs={
                    "type": "datetime-local", "step": "1",
                    "class": UnfoldAdminTextInputWidget().attrs["class"],
                }),
            )
        end = self.fields["ends_at"]
        end.help_text = "Calculated from the selected plan and start time. Access ends at this time."
        end.disabled = True
        end.required = False
        if not new:
            self.fields["starts_at"].disabled = True
            end.help_text = "The issued term is fixed. Activate a new subscription to renew."

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        org, plan, start = data["organisation"], data["plan"], data["starts_at"]
        if self.instance.pk:
            # No paid-to-trial conversion, renewal by date edit or resurrection.
            if data["status"] not in (self.instance.status, "cancelled", "expired"):
                self.add_error("status", "Activate a new subscription to change or renew a plan.")
            return data
        locked = OrganisationMaster.objects.select_for_update().only("is_active").get(pk=org.pk)
        if not locked.is_active:
            raise ValidationError("Restore this organisation before activating a plan.")
        plan = PlanMaster.objects.select_for_update().filter(pk=plan.pk, is_active=True, price__gt=0,
                                                           billing_days__gt=0).first()
        if not plan:
            raise ValidationError("This plan is unavailable. Reload and choose an active plan.")
        if plan.max_outlets and locked.outlets.filter(is_active=True).count() > plan.max_outlets:
            raise ValidationError(f"This plan supports {plan.max_outlets} active outlets. Choose a larger plan or deactivate extra outlets first.")
        if data["amount_paid"] != plan.price:
            self.add_error("amount_paid", "The amount collected must match the current plan price.")
        ref = data["payment_reference"].upper()
        if LicenseMaster.objects.filter(payment_reference=ref).exists():
            self.add_error("payment_reference", "This payment reference has already been used.")
        data["payment_reference"] = ref
        try:
            end = data["ends_at"] = start + timedelta(days=plan.billing_days)
        except OverflowError:
            self.add_error("starts_at", "This plan extends beyond the supported date range.")
            return data
        now = timezone.now()
        if end <= now:
            self.add_error("starts_at", "Choose a current or future billing period.")
            return data
        overlap = SubscriptionMaster.objects.filter(
            organisation=org, starts_at__lt=end, ends_at__gt=start, status__in=["active", "trial"],
        )
        replaceable = Q(status="trial", starts_at__lt=start, ends_at__gt=now)
        self.trials = overlap.filter(replaceable)
        conflict = overlap.exclude(replaceable).order_by("-ends_at").first()
        if conflict:
            until = timezone.localtime(conflict.ends_at)
            self.add_error("starts_at", f"Another subscription overlaps. Choose a start on or after {until:%d %b %Y, %H:%M:%S}.")
        return data


@admin.register(SubscriptionMaster)
class SubscriptionAdmin(SuperuserOnlyAdminMixin, ManagedAdmin):
    form = SubscriptionForm

    def get_fields(self, request, obj=None):
        if obj is not None:
            # Existing subscriptions omit both payment inputs.
            return self.form.Meta.fields
        return super().get_fields(request, obj)
    
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except IntegrityError:
            # Different organisations can race to submit the same receipt.
            # Django has rolled back the entire activation, including trial changes.
            ref = request.POST.get("payment_reference", "").strip().upper()
            if object_id or not ref or not LicenseMaster.objects.filter(payment_reference=ref).exists():
                raise
            # Rebind the original form so the reference error appears inline.
            return super().changeform_view(request, object_id, form_url, extra_context)

    def get_exclude(self, request, obj=None):
        if obj is None:
            return ("status",)
        return super().get_exclude(request, obj)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        if hasattr(request, "minty_org"):
            if not request.minty_org.email:
                messages.warning(request, "Add an organisation email in Business profile before activation to receive the plan confirmation.")
            current = get_valid_subscription(request.minty_org)
            if current and current.status == SubscriptionMaster.STATUS_ACTIVE:
                start = timezone.localtime(current.ends_at)
                if start.microsecond:
                    start += timedelta(seconds=1)
                initial["starts_at"] = start.replace(microsecond=0)
        return initial

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change:
            obj.save(update_fields=["status"])
            return
        for trial in getattr(form, "trials", ()):
            previous = trial.ends_at
            trial.ends_at = obj.starts_at
            trial.save(update_fields=["ends_at"])
            self.log_change(request, trial, f"Trial end changed from {previous} to {obj.starts_at} for plan activation.")
        obj.save(payment=(form.cleaned_data["amount_paid"], form.cleaned_data["payment_reference"], request.user))
        if not obj.organisation.email:
            messages.warning(request, "No organisation email is on file. Minty cannot send a plan confirmation without it.")

    list_display = (
        "organisation",
        "plan",
        "status",
        "starts_at",
        "ends_at",
    )

    list_filter = ("status",)
    list_select_related = ("organisation", "plan")
    search_fields = ("organisation__name", "organisation__organisation_id", "plan__name")
    autocomplete_fields = ("organisation",)


# =========================================================
# COUPON ADMIN
# =========================================================

@admin.register(PlatformCouponMaster)
class PlatformCouponAdmin(ModelAdmin):

    list_display = (
        "code",
        "discount_percent",
        "is_active",
        "valid_until",
    )


@admin.register(PlatformCouponRedemptionMaster)
class PlatformCouponRedemptionAdmin(ModelAdmin):

    list_display = (
        "coupon",
        "organisation",
        "redeemed_at",
    )


class CouponCodeInline(TabularInline):
    model = CouponCodeMaster
    extra = 0
    readonly_fields = ("created_at",)


@admin.register(CouponMaster)
class OrganisationCouponAdmin(ManagedAdmin):
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "created_by") if hasattr(request, "minty_org") else fields

    def save_model(self, request, obj, form, change):
        if not change and hasattr(request, "minty_org"):
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    list_display = (
        "name", "organisation", "discount_type", "discount_value",
        "is_active", "valid_from", "valid_until", "created_at",
    )
    list_filter = ("is_active", "discount_type", "first_order_only")
    search_fields = ("name", "organisation__name", "organisation__organisation_id", "codes__code")
    readonly_fields = ("created_at", "updated_at")
    filter_horizontal = ("applicable_outlets", "applicable_categories", "applicable_items")
    inlines = (CouponCodeInline,)


@admin.register(CouponCodeMaster)
class CouponCodeAdmin(ManagedAdmin):
    list_display = ("code", "coupon", "organisation", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("code", "coupon__name", "organisation__name", "organisation__organisation_id")
    readonly_fields = ("created_at",)


@admin.register(CouponRedemptionMaster)
class OrganisationCouponRedemptionAdmin(ModelAdmin):
    list_display = (
        "coupon_code", "organisation", "outlet", "bill_reference",
        "customer_reference", "discount_amount", "status", "redeemed_at",
    )
    list_filter = ("status", "organisation", "redeemed_at")
    search_fields = ("coupon_code__code", "bill_reference", "customer_reference", "organisation__name")
    readonly_fields = tuple(field.name for field in CouponRedemptionMaster._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and False

    def has_delete_permission(self, request, obj=None):
        return False


# =========================================================
# NOTIFICATION ADMIN
# =========================================================

@admin.register(NotificationMaster)
class NotificationAdmin(ModelAdmin):

    list_display = (
        "title",
        "organisation",
        "recipient",
        "kind",
        "read_at",
        "created_at",
    )

    list_filter = (
        "kind",
        "organisation",
        "read_at",
    )

    search_fields = (
        "title",
        "message",
        "organisation__name",
        "recipient__phone_number",
    )


# =========================================================
# GST REGISTRATION ADMIN
# =========================================================

@admin.register(GSTRegistrationMaster)
class GSTRegistrationAdmin(
    SuperuserOnlyAdminMixin,
    ManagedAdmin,
):

    list_display = (
        "gstin",
        "legal_name",
        "organisation",
        "registration_type",
        "state_name",
        "status",
    )

    list_filter = (
        "registration_type",
        "status",
        "state_name",
    )

    search_fields = (
        "gstin",
        "legal_name",
        "trade_name",
        "organisation__name",
        "organisation__organisation_id",
    )

    autocomplete_fields = ("organisation",)

    readonly_fields = (
        "created_at",
        "updated_at",
    )

    fieldsets = (
        ("Organisation", {
            "fields": ("organisation",)
        }),
        ("GST Registration", {
            "fields": (
                "gstin",
                "legal_name",
                "trade_name",
                "registration_type",
                "registration_date",
                "status",
            )
        }),
        ("Business Details", {
            "fields": (
                "state_name",
                "registered_address",
                "pincode",
                "email",
                "contact_number",
            )
        }),
        ("System Information", {
            "fields": (
                "created_at",
                "updated_at",
            )
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organisation"
        )

    def has_delete_permission(self, request, obj=None):
        # Change status to Cancelled instead of deleting a registration.
        return False


# =========================================================
# OUTLET GST REGISTRATION ASSIGNMENT ADMIN
# =========================================================

class OutletGSTRegistrationForm(forms.ModelForm):

    class Meta:
        model = OutletGSTRegistrationMaster
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()

        organisation = cleaned_data.get("organisation")
        outlet = cleaned_data.get("outlet")
        registration = cleaned_data.get("gst_registration")
        is_active = cleaned_data.get("is_active")

        if organisation and outlet:
            if outlet.organisation_id != organisation.pk:
                raise ValidationError(
                    "The selected outlet does not belong "
                    "to the selected organisation."
                )

        if organisation and registration:
            if registration.organisation_id != organisation.pk:
                raise ValidationError(
                    "The GST registration does not belong "
                    "to the selected organisation."
                )

        if is_active and registration:
            if registration.status != GSTRegistrationMaster.STATUS_ACTIVE:
                raise ValidationError(
                    "A suspended or cancelled GST registration "
                    "cannot be actively assigned."
                )

        return cleaned_data


@admin.register(OutletGSTRegistrationMaster)
class OutletGSTRegistrationAdmin(
    SuperuserOnlyAdminMixin,
    ManagedAdmin,
):

    form = OutletGSTRegistrationForm

    list_display = (
        "outlet",
        "organisation",
        "gst_registration",
        "is_active",
        "assigned_at",
    )

    list_filter = (
        "organisation",
        "is_active",
    )

    search_fields = (
        "outlet__name",
        "gst_registration__gstin",
        "organisation__organisation_id",
    )

    autocomplete_fields = (
        "organisation",
        "outlet",
        "gst_registration",
    )

    readonly_fields = ("assigned_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organisation",
            "outlet",
            "gst_registration",
        )

    def has_delete_permission(self, request, obj=None):
        # Deactivate an assignment instead of deleting it.
        return False


# =========================================================
# ORGANISATION GST SETTINGS ADMIN
# =========================================================

@admin.register(OrganisationGSTSettingsMaster)
class OrganisationGSTSettingsAdmin(
    SuperuserOnlyAdminMixin,
    ManagedAdmin,
):

    list_display = (
        "organisation",
        "enable_gst_billing",
        "enable_non_gst_billing",
        "default_billing_mode",
        "price_mode",
        "updated_at",
    )

    list_filter = (
        "enable_gst_billing",
        "enable_non_gst_billing",
        "default_billing_mode",
        "price_mode",
    )

    search_fields = (
        "organisation__name",
        "organisation__organisation_id",
    )

    autocomplete_fields = ("organisation",)

    readonly_fields = (
        "created_at",
        "updated_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organisation"
        )

    def has_delete_permission(self, request, obj=None):
        return False


# =========================================================
# HSN / SAC MASTER ADMIN
# =========================================================

@admin.register(HsnSacMaster)
class HsnSacAdmin(
    SuperuserOnlyAdminMixin,
    ModelAdmin,
):

    list_display = (
        "code",
        "classification_type",
        "description",
        "is_active",
        "updated_at",
    )

    list_filter = (
        "classification_type",
        "is_active",
    )

    search_fields = (
        "code",
        "description",
        "search_keywords",
    )

    readonly_fields = (
        "created_at",
        "updated_at",
    )

    fieldsets = (
        ("Classification", {
            "fields": (
                "code",
                "classification_type",
                "description",
            )
        }),
        ("Search Configuration", {
            "fields": (
                "search_keywords",
                "is_active",
            ),
            "description": (
                "Add useful product or service keywords "
                "to improve Minty's HSN/SAC suggestions."
            ),
        }),
        ("System Information", {
            "fields": (
                "created_at",
                "updated_at",
            )
        }),
    )

    def has_delete_permission(self, request, obj=None):
        # Deactivate unused classifications instead of deleting them.
        return False


# =========================================================
# HSN / SAC TAX RATE ADMIN
# =========================================================

@admin.register(HsnSacTaxRateMaster)
class HsnSacTaxRateAdmin(
    SuperuserOnlyAdminMixin,
    ModelAdmin,
):

    list_display = (
        "hsn_sac",
        "tax_treatment",
        "gst_rate",
        "cess_rate",
        "effective_from",
        "effective_until",
        "is_active",
    )

    list_filter = (
        "tax_treatment",
        "is_active",
        "effective_from",
    )

    search_fields = (
        "hsn_sac__code",
        "hsn_sac__description",
    )

    autocomplete_fields = ("hsn_sac",)

    readonly_fields = ("created_at",)

    fieldsets = (
        ("HSN / SAC Classification", {
            "fields": ("hsn_sac",)
        }),
        ("Tax Treatment", {
            "fields": (
                "tax_treatment",
                "gst_rate",
                "cess_rate",
            )
        }),
        ("Validity Period", {
            "fields": (
                "effective_from",
                "effective_until",
                "is_active",
            ),
            "description": (
                "When a tax rate changes, add a new record "
                "with the new effective date. Existing records "
                "are retained as historical records."
            ),
        }),
        ("System Information", {
            "fields": ("created_at",)
        }),
    )

    def get_readonly_fields(self, request, obj=None):
        if obj:
            # Existing tax-rate records are immutable.
            return tuple(
                field.name
                for field in self.model._meta.fields
            )

        return self.readonly_fields

    def has_delete_permission(self, request, obj=None):
        # Never delete historical tax-rate records.
        return False



# ---------------------------------------------------------
# PRINT SETTINGS ADMIN
# ---------------------------------------------------------

class PrintLogoForm(forms.ModelForm):
    def clean_logo(self):
        from django.core.files.uploadedfile import UploadedFile

        from .printing import validate_logo_upload

        logo = self.cleaned_data.get("logo")
        return validate_logo_upload(logo) if isinstance(logo, UploadedFile) else logo


@admin.register(OrganisationPrintSettingsMaster)
class OrganisationPrintSettingsAdmin(ManagedAdmin):
    form = PrintLogoForm

    list_display = (
        "organisation",
        "bill_type",
        "paper_size",
        "template_style",
        "print_method",
        "auto_print_bill",
        "auto_print_kot",
        "updated_at",
    )

    list_filter = (
        "bill_type",
        "paper_size",
        "template_style",
        "print_method",
        "auto_print_bill",
        "auto_print_kot",
    )

    search_fields = (
        "organisation__name",
        "printer_name",
    )

    readonly_fields = (
        "created_at",
        "updated_at",
    )

    fieldsets = (
        (
            "Organisation",
            {
                "fields": ("organisation",),
            },
        ),
        (
            "Bill Design",
            {
                "fields": (
                    "bill_type",
                    "paper_size",
                    "template_style",
                    "logo",
                    "header_message",
                    "footer_message",
                ),
            },
        ),
        (
            "Bill Information",
            {
                "fields": (
                    "show_address",
                    "show_gstin",
                    "show_customer",
                    "show_tax",
                ),
            },
        ),
        (
            "Printer Settings",
            {
                "fields": (
                    "print_method",
                    "printer_name",
                    "auto_print_bill",
                    "auto_print_kot",
                    "number_of_copies",
                ),
            },
        ),
        (
            "Print Preferences",
            {
                "fields": (
                    "allow_reprint",
                    "duplicate_watermark",
                ),
            },
        ),
        (
            "Timestamps",
            {
                "fields": (
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )


@admin.register(OutletPrintSettingsMaster)
class OutletPrintSettingsAdmin(ManagedAdmin):
    form = PrintLogoForm

    list_display = (
        "outlet",
        "get_organisation",
        "bill_type",
        "paper_size",
        "template_style",
        "print_method",
        "auto_print_bill",
        "auto_print_kot",
        "updated_at",
    )

    list_filter = (
        "bill_type",
        "paper_size",
        "template_style",
        "print_method",
        "auto_print_bill",
        "auto_print_kot",
        "remove_organisation_logo",
    )

    search_fields = (
        "outlet__name",
        "outlet__organisation__name",
        "printer_name",
    )

    readonly_fields = (
        "created_at",
        "updated_at",
    )

    @admin.display(description="Organisation")
    def get_organisation(self, obj):
        return obj.outlet.organisation

    fieldsets = (
        (
            "Outlet",
            {
                "fields": (
                    "outlet",
                ),
            },
        ),
        (
            "Bill Design Overrides",
            {
                "fields": (
                    "bill_type",
                    "paper_size",
                    "template_style",
                    "logo",
                    "remove_organisation_logo",
                    "header_message",
                    "footer_message",
                ),
            },
        ),
        (
            "Bill Information Overrides",
            {
                "fields": (
                    "show_address",
                    "show_gstin",
                    "show_customer",
                    "show_tax",
                ),
            },
        ),
        (
            "Printer Settings Overrides",
            {
                "fields": (
                    "print_method",
                    "printer_name",
                    "auto_print_bill",
                    "auto_print_kot",
                    "number_of_copies",
                ),
            },
        ),
        (
            "Print Preferences Overrides",
            {
                "fields": (
                    "allow_reprint",
                    "duplicate_watermark",
                ),
            },
        ),
        (
            "Timestamps",
            {
                "fields": (
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )


for model in (
    MenuItemHsnSacVerificationMaster,
    InventoryStockBalanceMaster,
    InventoryStockMovementMaster,
):
    try:
        admin.site.register(model, ModelAdmin)
    except AlreadyRegistered:
        pass

# POS foundation: financial tables are inspection-only, even for superusers.
from .models import (
    CustomerMaster, OrganisationPOSSettingsMaster, OutletPOSSettingsMaster,
    OrderMaster, OrderItemMaster, OrderPaymentMaster, InvoiceMaster,
    InvoiceSequenceMaster, OrganisationPaymentTypeMaster, PaymentConfirmation, PaymentRefund,
)


class POSReadOnlyAdmin(SuperuserOnlyAdminMixin, ManagedAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return tuple(f.name for f in self.model._meta.fields)


@admin.register(EmailDelivery)
class EmailDeliveryAdmin(POSReadOnlyAdmin):
    list_display = ("kind", "source_id", "state", "attempts", "last_error", "updated_at")
    list_filter = ("kind", "state")


@admin.register(ReceiptDispatch)
class ReceiptDispatchAdmin(POSReadOnlyAdmin):
    list_display = ("invoice", "channel", "state", "created_at", "updated_at")
    list_filter = ("channel", "state")
    list_select_related = ("invoice",)


@admin.register(OrderMaster)
class POSOrderAdmin(POSReadOnlyAdmin):
    list_display = ('public_id', 'organisation', 'outlet', 'status', 'total', 'created_at')
    list_filter = ('status', 'organisation', 'outlet')
    search_fields = ("public_id", "organisation__name", "organisation__organisation_id", "outlet__name")
    list_select_related = ('organisation', 'outlet')
    ordering = ("-created_at", "-pk")


@admin.register(CustomerMaster)
class CustomerAdmin(POSReadOnlyAdmin):
    search_fields = ("name", "phone_number", "email")
    list_display = ("name", "organisation", "phone_number", "is_active")
    list_select_related = ("organisation",)


for pos_model in (OrderItemMaster, InvoiceSequenceMaster):
    admin.site.register(pos_model, POSReadOnlyAdmin)


@admin.register(OrderPaymentMaster)
class POSPaymentAdmin(POSReadOnlyAdmin):
    list_display = ("order", "method_name", "amount", "verification_label", "created_at")
    list_filter = ("method_category", "cashier_confirmed_upi")
    list_select_related = ("order",)
    search_fields = ("order__public_id", "order__organisation__name", "reference")
    ordering = ("-created_at", "-pk")


@admin.register(InvoiceMaster)
class POSInvoiceAdmin(POSReadOnlyAdmin):
    list_display = ("number", "order", "issued_at", "print_requests")
    list_select_related = ("order",)
    search_fields = ("number", "order__public_id", "order__organisation__name")
    ordering = ("-issued_at", "-pk")


@admin.register(OrganisationPaymentTypeMaster)
class POSPaymentTypeAdmin(POSReadOnlyAdmin):
    list_display = ("name", "organisation", "category", "is_active")
    list_filter = ("category", "is_active")
    list_select_related = ("organisation",)
    search_fields = ("name", "organisation__name", "organisation__organisation_id")


@admin.register(PaymentConfirmation)
class PaymentConfirmationAdmin(POSReadOnlyAdmin):
    list_display = ("reference", "organisation", "outlet", "amount", "currency", "received_at")
    list_select_related = ("organisation", "outlet")
    search_fields = ("reference", "order_id", "merchant", "organisation__organisation_id")
    ordering = ("-received_at", "-pk")


@admin.register(PaymentRefund)
class PaymentRefundAdmin(POSReadOnlyAdmin):
    list_display = ("reference", "confirmation", "merchant", "amount", "received_at")
    list_select_related = ("confirmation",)
    search_fields = ("reference", "confirmation__reference", "merchant")
    ordering = ("-received_at", "-pk")


@admin.register(OrganisationPOSSettingsMaster, OutletPOSSettingsMaster)
class POSSettingsAdmin(SuperuserOnlyAdminMixin, ManagedAdmin):
    def get_list_display(self, request):
        parent = "organisation" if self.model is OrganisationPOSSettingsMaster else "outlet"
        return (parent, "enable_dine_in", "enable_takeaway", "enable_delivery", "updated_at")

    def get_list_select_related(self, request):
        return ("organisation",) if self.model is OrganisationPOSSettingsMaster else ("outlet__organisation",)

    def get_search_fields(self, request):
        if self.model is OrganisationPOSSettingsMaster:
            return ("organisation__name", "organisation__organisation_id")
        return ("outlet__name", "outlet__organisation__name", "outlet__organisation__organisation_id")



# Django's platform groups retain their normal permissions and use the Unfold form layout.
admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(DjangoGroupAdmin, ModelAdmin):
    pass


admin.site.index_template = "main/versabill_overview.html"
