
import json
import re

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.admin import GroupAdmin as DjangoGroupAdmin, UserAdmin as DjangoUserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.contrib.admin.sites import AlreadyRegistered
from django.db import transaction
from django.template.response import TemplateResponse
from django.urls import reverse

from unfold.admin import ModelAdmin, TabularInline
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm
from .crypto import encrypt_secret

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
    PlanMaster,
    SubscriptionMaster,
    PlatformCouponMaster,
    PlatformCouponRedemptionMaster,
    CouponMaster,
    CouponCodeMaster,
    CouponRedemptionMaster,
    NotificationMaster,
    SmsProviderMaster,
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
# SMS PROVIDER ADMIN
# =========================================================

class SmsProviderForm(forms.ModelForm):

    password = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text=(
            "Enter the Message Central account password. "
            "Leave blank when editing to retain the existing password."
        ),
    )

    class Meta:
        model = SmsProviderMaster
        fields = (
            "provider_name",
            "base_url",
            "customer_id",
            "email",
            "country_code",
            "is_enabled",
        )

    def clean_password(self):
        password = self.cleaned_data.get("password")

        if not self.instance.pk and not password:
            raise forms.ValidationError(
                "A password is required when creating the SMS provider configuration."
            )

        return password

    def save(self, commit=True):
        obj = super().save(commit=False)

        password = self.cleaned_data.get("password")

        if password:
            obj.password_encrypted = encrypt_secret(password)

        if commit:
            obj.save()

        return obj


@admin.register(SmsProviderMaster)
class SmsProviderAdmin(SuperuserOnlyAdminMixin, ModelAdmin):

    form = SmsProviderForm

    list_display = (
        "provider_name",
        "customer_id",
        "email",
        "country_code",
        "is_enabled",
        "updated_at",
    )

    readonly_fields = ("updated_at",)

    def has_add_permission(self, request):
        return (
            request.user.is_superuser
            and not SmsProviderMaster.objects.exists()
        )

    def has_delete_permission(self, request, obj=None):
        return False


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

    list_display = (
        "trial_days",
        "updated_at",
    )

    readonly_fields = ("updated_at",)

    fieldsets = (
        ("Trial", {"fields": ("trial_days", "updated_at")}),
        (
            "Plan expiry reminder",
            {
                "description": (
                    "Sent at noon three days before expiry. Available placeholders: "
                    "${organisation_name}, ${organisation_id}, ${plan_name}, ${expiry_date}."
                ),
                "fields": ("expiry_reminder_enabled", "expiry_reminder_subject", "expiry_reminder_body"),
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
        return (
            request.user.is_superuser
            and not PlatformSettingMaster.objects.exists()
        )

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

@admin.register(OrganisationMaster)
class OrganisationAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
    actions = ("archive_selected_organisations",)

    list_display = (
        "name",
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
class OutletAdmin(ModelAdmin):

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

@admin.register(RoleMaster)
class RoleAdmin(ModelAdmin):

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
class RolePermissionAdmin(ModelAdmin):

    list_display = (
        "role",
        "permission",
    )

    list_filter = (
        "role__organisation",
    )


@admin.register(OrganisationMembershipMaster)
class MembershipAdmin(ModelAdmin):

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
        "user__phone_number",
        "organisation__organisation_id",
    )


@admin.register(UserOutletAssignmentMaster)
class OutletAssignmentAdmin(ModelAdmin):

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

@admin.register(PlanMaster)
class PlanAdmin(ModelAdmin):

    list_display = (
        "name",
        "code",
        "price",
        "billing_days",
        "is_active",
    )


@admin.register(SubscriptionMaster)
class SubscriptionAdmin(ModelAdmin):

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
class OrganisationCouponAdmin(ModelAdmin):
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
class CouponCodeAdmin(ModelAdmin):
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
    ModelAdmin,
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
    ModelAdmin,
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
    ModelAdmin,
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
class OrganisationPrintSettingsAdmin(ModelAdmin):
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
class OutletPrintSettingsAdmin(ModelAdmin):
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


class POSReadOnlyAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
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


for pos_model in (CustomerMaster, OrderItemMaster, InvoiceSequenceMaster):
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
class POSSettingsAdmin(SuperuserOnlyAdminMixin, ModelAdmin):
    pass



# Django's platform groups retain their normal permissions and use the Unfold form layout.
admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(DjangoGroupAdmin, ModelAdmin):
    pass


admin.site.index_template = "main/versabill_overview.html"
