import uuid
import secrets
import string
import re
from contextlib import nullcontext
from decimal import Decimal
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
)
from django.db import IntegrityError, models, router, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify


from .platform_email_templates import (
    DEFAULT_ACTIVATION_BODY, DEFAULT_ACTIVATION_SUBJECT,
    DEFAULT_EXPIRED_BODY,
    DEFAULT_EXPIRED_SUBJECT,
    DEFAULT_HOT_LEAD_BODY,
    DEFAULT_HOT_LEAD_SUBJECT,
    DEFAULT_MEMBER_WELCOME_BODY,
    DEFAULT_MEMBER_WELCOME_SUBJECT,
    DEFAULT_REMINDER_BODY,
    DEFAULT_REMINDER_SUBJECT,
    DEFAULT_WELCOME_BODY,
    DEFAULT_WELCOME_SUBJECT,
)


def generate_organisation_id():
    return f"MK{secrets.token_hex(4).upper()}"


def generate_outlet_code(organisation):
    """
    Generate a globally unique outlet code:
    organisation_id + 5 random uppercase letters/digits.
    """
    characters = string.ascii_uppercase + string.digits
    prefix = organisation.organisation_id

    while True:
        suffix = "".join(secrets.choice(characters) for _ in range(5))
        code = f"{prefix}{suffix}"

        if not OutletMaster.objects.filter(code=code).exists():
            return code


class UserMaster(AbstractUser):
    """
    A global user identity with one workspace sign-in email and optional
    legacy phone number. A user may belong to multiple organisations.
    """

    phone_number = models.CharField(max_length=16, unique=True, db_index=True, null=True, blank=True)
    login_email = models.EmailField(max_length=254, unique=True, null=True, blank=True, editable=False)

    class Meta:
        db_table = "user_master"

    def __str__(self):
        return self.login_email or self.phone_number or self.username


class AuthenticatorDevice(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    secret_encrypted = models.TextField()
    last_counter = models.BigIntegerField(default=-1)
    version = models.UUIDField(default=uuid.uuid4, editable=False)
    recovery_hashes = models.JSONField(default=list)


class OrganisationMaster(models.Model):
    SIGNUP_TRIAL_DAYS = 10
    DEFAULT_BUSINESS_CATEGORY = "Café / Restaurant"

    # Stored strings match the onboarding cards. Keep optional profiles blank.
    BUSINESS_CATEGORIES = (
        "Retail & Grocery", "Café / Restaurant", "Restaurant", "Bakery / Food business",
        "Fashion & Apparel", "Electronics", "Salon & Wellness",
        "Wholesale & Distribution", "Services", "Other",
    )

    @classmethod
    def category_value(cls, value):
        key = " ".join(value.casefold().replace("é", "e").split())
        for category in cls.BUSINESS_CATEGORIES:
            if key == category.casefold().replace("é", "e"):
                return category
        if key in {"cafe", "cafe/restaurant", "restaurant / cafe", "cafe & restaurant",
                   "restaurant & cafe", "restaurant/cafe"}:
            return "Café / Restaurant"
        if key == "retail":
            return "Retail & Grocery"
        return "" if not key else None

    name = models.CharField(max_length=180)

    organisation_id = models.CharField(
        max_length=12,
        unique=True,
        default=generate_organisation_id,
        db_index=True,
    )

    business_category = models.CharField(max_length=80, blank=True, default=DEFAULT_BUSINESS_CATEGORY)
    phone_number = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    pending_welcome_email = models.EmailField(blank=True, editable=False)
    website = models.URLField(max_length=255, blank=True)
    address = models.TextField(blank=True)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "organisation_master"
        indexes = [models.Index(fields=("pending_welcome_email",), name="minty_welcome_pending")]
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.organisation_id})"


class OutletMaster(models.Model):
    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="outlets",
    )

    name = models.CharField(max_length=150)

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        editable=False,
    )

    phone_number = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    website = models.URLField(max_length=255, blank=True)
    address = models.TextField(blank=True)
    default_gst_registration = models.ForeignKey(
        "main.GSTRegistrationMaster",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="default_outlets",
    )

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "outlet_master"
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "name"],
                name="unique_outlet_name_per_org",
            )
        ]

    def clean(self):
        super().clean()

        if (
            self.default_gst_registration_id
            and self.organisation_id
            and self.default_gst_registration.organisation_id != self.organisation_id
        ):
            raise ValidationError({
                "default_gst_registration": (
                    "The GST registration does not belong to this organisation."
                )
            })

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = generate_outlet_code(self.organisation)

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.organisation.name} - {self.name}"


class PermissionMaster(models.Model):
    code = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=120)
    module = models.CharField(max_length=60)

    class Meta:
        db_table = "permission_master"
        ordering = ["module", "name"]

    def __str__(self):
        return self.name


class RoleMaster(models.Model):
    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="roles",
    )
    name = models.CharField(max_length=100)
    code = models.SlugField(max_length=60)
    is_system = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    permissions = models.ManyToManyField(
        PermissionMaster,
        through="RolePermissionMaster",
        related_name="roles",
        blank=True,
    )

    class Meta:
        db_table = "role_master"
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "code"],
                name="unique_role_code_per_org",
            )
        ]

    def __str__(self):
        return f"{self.organisation.name} - {self.name}"


class RolePermissionMaster(models.Model):
    role = models.ForeignKey(
        RoleMaster,
        on_delete=models.CASCADE,
        related_name="role_permissions",
    )
    permission = models.ForeignKey(
        PermissionMaster,
        on_delete=models.CASCADE,
    )

    class Meta:
        db_table = "role_permission_master"
        constraints = [
            models.UniqueConstraint(
                fields=["role", "permission"],
                name="unique_role_permission",
            )
        ]


class OrganisationMembershipMaster(models.Model):
    ROLE_OWNER = "owner"
    ROLE_ADMIN = "admin"
    ROLE_STAFF = "staff"

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        "main.UserMaster",
        on_delete=models.CASCADE,
        related_name="organisation_memberships",
    )
    role = models.ForeignKey(
        RoleMaster,
        on_delete=models.PROTECT,
        related_name="memberships",
    )
    is_active = models.BooleanField(default=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    notifications_seen_at = models.DateTimeField(null=True, editable=False)
    invitation_expires_at = models.DateTimeField(null=True, blank=True)
    display_name = models.CharField(max_length=150, blank=True)
    contact_email = models.EmailField(blank=True)

    @property
    def staff_name(self):
        return self.display_name or self.user.get_full_name() or self.user.username

    class Meta:
        db_table = "organisation_membership_master"
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "user"],
                name="unique_user_membership_per_org",
            )
        ]

    def clean(self):
        super().clean()

        if (
            self.role_id
            and self.organisation_id
            and self.role.organisation_id != self.organisation_id
        ):
            raise ValidationError({
                "role": "This role does not belong to the organisation."
            })

    def __str__(self):
        return f"{self.user} - {self.organisation.organisation_id}"


class UserOutletAssignmentMaster(models.Model):
    membership = models.ForeignKey(
        OrganisationMembershipMaster,
        on_delete=models.CASCADE,
        related_name="outlet_assignments",
    )
    outlet = models.ForeignKey(
        OutletMaster,
        on_delete=models.CASCADE,
        related_name="user_assignments",
    )
    is_active = models.BooleanField(default=True)
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "user_outlet_assignment_master"
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "outlet"],
                name="unique_membership_outlet",
            )
        ]

    def clean(self):
        super().clean()

        if (
            self.membership_id
            and self.outlet_id
            and self.membership.organisation_id != self.outlet.organisation_id
        ):
            raise ValidationError({
                "outlet": "This outlet does not belong to the member's organisation."
            })

    def __str__(self):
        return f"{self.membership.user} - {self.outlet.name}"


class MemberWelcomeEmail(models.Model):
    membership = models.ForeignKey(OrganisationMembershipMaster, on_delete=models.CASCADE)
    recipient = models.EmailField()
    invitation_expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "invitation_expires_at"],
                name="unique_member_welcome_invite",
            ),
        ]


class EmailDelivery(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Retry scheduled"
        SENDING = "sending", "Claimed"
        ACCEPTED = "accepted", "Accepted by provider"
        FAILED = "failed", "Failed"
        UNCERTAIN = "uncertain", "Acceptance uncertain"

    kind = models.CharField(max_length=24)
    source_id = models.PositiveBigIntegerField()
    generation = models.CharField(max_length=48, blank=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=80, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("kind", "source_id", "generation"), name="minty_email_delivery_key",
        )]
        indexes = [
            models.Index(fields=("kind", "state", "available_at"), name="minty_email_delivery_due"),
            models.Index(fields=("state", "available_at"), name="minty_mail_deadline"),
        ]


class PlatformSettingMaster(models.Model):
    """
    One platform-wide configuration row.
    Only Django superusers should edit this model.
    """

    trial_days = models.PositiveIntegerField(default=10)
    activation_email_enabled = models.BooleanField(default=True)
    activation_email_subject = models.CharField(max_length=200, default=DEFAULT_ACTIVATION_SUBJECT)
    activation_email_body = models.TextField(default=DEFAULT_ACTIVATION_BODY)
    expiry_reminder_enabled = models.BooleanField(default=True)
    expiry_reminder_subject = models.CharField(max_length=200, default=DEFAULT_REMINDER_SUBJECT)
    expiry_reminder_body = models.TextField(default=DEFAULT_REMINDER_BODY)
    subscription_expired_email_enabled = models.BooleanField(default=True)
    subscription_expired_email_subject = models.CharField(max_length=200, default=DEFAULT_EXPIRED_SUBJECT)
    subscription_expired_email_body = models.TextField(default=DEFAULT_EXPIRED_BODY)
    welcome_email_enabled = models.BooleanField(default=True)
    welcome_email_subject = models.CharField(max_length=200, default=DEFAULT_WELCOME_SUBJECT)
    welcome_email_body = models.TextField(default=DEFAULT_WELCOME_BODY)
    member_welcome_email_enabled = models.BooleanField(default=True)
    member_welcome_email_subject = models.CharField(max_length=200, default=DEFAULT_MEMBER_WELCOME_SUBJECT)
    member_welcome_email_body = models.TextField(default=DEFAULT_MEMBER_WELCOME_BODY)
    hot_lead_confirmation_enabled = models.BooleanField(default=True)
    hot_lead_confirmation_subject = models.CharField(max_length=200, default=DEFAULT_HOT_LEAD_SUBJECT)
    hot_lead_confirmation_body = models.TextField(default=DEFAULT_HOT_LEAD_BODY)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_setting_master"

    def __str__(self):
        return "Minty platform settings"

    @classmethod
    def get_settings(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


def generate_hot_lead_reference():
    alphabet = string.ascii_uppercase + string.digits
    code = "".join(secrets.choice(alphabet) for _ in range(6))
    if code.isdigit():
        code = secrets.choice(string.ascii_uppercase) + code[1:]
    return f"MK-{code}"


class HotLeadMaster(models.Model):
    class BusinessType(models.TextChoices):
        RETAIL = "retail", "Retail store"
        RESTAURANT = "restaurant", "Café / Restaurant"
        BAKERY = "bakery", "Bakery / Food business"
        WHOLESALE = "wholesale", "Wholesale / Distribution"
        SERVICE = "service", "Service business"
        OTHER = "other", "Other"

    class EnquiryType(models.TextChoices):
        DEMO = "demo", "Product demonstration"
        PRICING = "pricing", "Pricing and plans"
        ONBOARDING = "onboarding", "Getting started"
        SUPPORT = "support", "Technical support"
        PARTNERSHIP = "partnership", "Partnership / reseller enquiry"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        NEW = "new", "New"
        CONTACTED = "contacted", "Contacted"

    class ConfirmationStatus(models.TextChoices):
        DISABLED = "disabled", "Disabled at submission"
        PENDING = "pending", "Queued"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    reference = models.CharField(max_length=9, unique=True, default=generate_hot_lead_reference, editable=False)
    submission_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=120)
    email = models.EmailField()
    phone = models.CharField(max_length=32, blank=True)
    business = models.CharField(max_length=20, choices=BusinessType)
    subject = models.CharField(max_length=20, choices=EnquiryType)
    message = models.TextField(max_length=3000)
    consent = models.BooleanField()
    status = models.CharField(max_length=16, choices=Status, default=Status.NEW)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmation_status = models.CharField(max_length=16, choices=ConfirmationStatus)
    confirmation_attempts = models.PositiveSmallIntegerField(default=0)
    confirmation_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "Hot lead"
        verbose_name_plural = "Hot leads"
        indexes = [
            models.Index(fields=("confirmation_status", "id"), name="hot_lead_confirmation_idx"),
        ]

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if not self._state.adding or force_update or update_fields is not None:
            return super().save(
                force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
            )

        using = using or router.db_for_write(type(self), instance=self)
        references = type(self)._base_manager.using(using)
        for attempt in range(5):
            try:
                # An autocommit INSERT is already atomic. Inside a caller's
                # transaction, a savepoint lets a reference collision be retried.
                insertion = (
                    nullcontext() if transaction.get_autocommit(using=using)
                    else transaction.atomic(using=using)
                )
                with insertion:
                    return super().save(force_insert=True, using=using)
            except IntegrityError:
                if attempt == 4 or not references.filter(reference=self.reference).exists():
                    raise
                self.reference = generate_hot_lead_reference()

    def __str__(self):
        return f"{self.reference} · {self.name}"


class Entitlements(models.Model):
    """Zero is unlimited. Access always also requires the appropriate workspace role."""
    max_outlets = models.PositiveIntegerField("Active outlets", default=0)
    daily_users = models.PositiveIntegerField("Distinct users per day", default=0,
                                              validators=[MaxValueValidator(10000)])
    daily_orders = models.PositiveIntegerField("Completed orders per day", default=0)
    tables = models.BooleanField("Tables and dine-in", default=True)
    kitchen = models.BooleanField("Kitchen and KOT", default=True)
    inventory = models.BooleanField("Inventory management", default=True)
    roles = models.BooleanField("Role and permission editor", default=True)
    reports = models.BooleanField("Reports and report exports", default=True)

    FEATURES = ("tables", "kitchen", "inventory", "roles", "reports")
    LIMITS = ("max_outlets", "daily_users", "daily_orders")

    class Meta:
        abstract = True


class PlanMaster(Entitlements):
    name = models.CharField(max_length=100)
    code = models.SlugField(unique=True)
    description = models.TextField(blank=True)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    billing_days = models.PositiveIntegerField(default=30)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "plan_master"

    def __str__(self):
        return self.name


class SubscriptionMaster(models.Model):
    STATUS_TRIAL = "trial"
    STATUS_ACTIVE = "active"
    STATUS_EXPIRED = "expired"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_TRIAL, "Trial"),
        (STATUS_ACTIVE, "Active"),
        (STATUS_EXPIRED, "Expired"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="subscriptions",
    )
    plan = models.ForeignKey(
        PlanMaster,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_TRIAL,
    )
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField()
    expiry_reminder_for = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "subscription_master"
        indexes = [models.Index(fields=("ends_at",), name="minty_subscription_end")]
        ordering = ["-created_at"]

    def clean(self):
        super().clean()

        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "End must be after the start."})

    @property
    def is_valid(self):
        return (
            self.status in [self.STATUS_TRIAL, self.STATUS_ACTIVE]
            and self.starts_at <= timezone.now() < self.ends_at
        )

    def save(self, *args, payment=None, **kwargs):
        # Issue the snapshot and term in the same transaction. Renewals must
        # insert a different subscription, never rewrite a purchased term.
        if not self._state.adding:
            if payment:
                raise ValidationError("Create a new subscription for a renewal.")
            return super().save(*args, **kwargs)
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            values = {"plan_name": "Free trial", "source": "trial"}
            if self.status == self.STATUS_ACTIVE:
                if not self.plan_id or not payment:
                    raise ValidationError("A paid activation requires a plan and payment confirmation.")
                plan = PlanMaster.objects.using(using).select_for_update().get(pk=self.plan_id)
                amount, reference, admin = payment
                if (not plan.is_active or not plan.billing_days or plan.price <= 0 or amount != plan.price
                        or not reference.strip() or not admin.is_active or not admin.is_staff or not admin.is_superuser
                        or self.ends_at != self.starts_at + timedelta(days=plan.billing_days)):
                    raise ValidationError("Invalid paid plan or payment confirmation.")
                values.update({field: getattr(plan, field) for field in plan.FEATURES + plan.LIMITS})
                values.update(source="payment", plan_name=plan.name, amount_paid=amount,
                              payment_reference=reference.strip().upper(), confirmed_by=admin)
            elif self.status != self.STATUS_TRIAL or self.plan_id or payment:
                raise ValidationError("Create a trial or a confirmed paid subscription.")
            super().save(*args, **kwargs)
            grant = LicenseMaster.objects.using(using).create(subscription=self, **values)
            # Keep the durable job in the issuing transaction. The worker sends
            # scheduled renewals only once their paid term has actually begun.
            if grant.source == "payment" and PlatformSettingMaster.get_settings().activation_email_enabled:
                EmailDelivery.objects.using(using).create(
                    kind="plan_activation", source_id=grant.pk, available_at=self.starts_at,
                )


class LicenseMaster(Entitlements):
    """One immutable grant per term. Organisation, start and expiry live on the parent term."""
    subscription = models.OneToOneField(SubscriptionMaster, related_name="license", on_delete=models.PROTECT)
    plan_name = models.CharField(max_length=100)
    source = models.CharField(max_length=12, choices=[("trial", "Trial"), ("payment", "Payment"),
                                                     ("legacy", "Pre-existing")])
    issued_at = models.DateTimeField(default=timezone.now)
    payment_reference = models.CharField(max_length=100, null=True, unique=True)
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)

    class Meta:
        db_table = "license_master"
        default_permissions = ("view",)

    @property
    def expires_at(self):
        return self.subscription.ends_at

    @property
    def organisation_id(self):
        return self.subscription.organisation_id

    @property
    def is_valid(self):
        return self.subscription.is_valid and (
            (self.source == "trial" and self.subscription.status == "trial")
            or (self.source in ("payment", "legacy") and self.subscription.status == "active")
        )

    def __str__(self):
        return f"{self.plan_name} · #{self.pk}"


class LicenseUsage(models.Model):
    """One counter per capped organisation and local day, shared across all outlets and workers."""
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.CASCADE, related_name="+")
    day = models.DateField()
    users = models.JSONField(default=list)
    orders = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "license_usage"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("organisation", "day"), name="unique_org_usage_day")]


class PlatformCouponMaster(models.Model):
    code = models.CharField(max_length=40, unique=True)
    discount_percent = models.PositiveSmallIntegerField(
        default=0,
        validators=[MaxValueValidator(100)],
    )
    is_active = models.BooleanField(default=True)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "coupon_master"

    def clean(self):
        super().clean()

        if (
            self.valid_from
            and self.valid_until
            and self.valid_until < self.valid_from
        ):
            raise ValidationError({
                "valid_until": "Valid until cannot be earlier than valid from."
            })

    def __str__(self):
        return self.code


class PlatformCouponRedemptionMaster(models.Model):
    coupon = models.ForeignKey(PlatformCouponMaster, on_delete=models.PROTECT)
    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
    )
    redeemed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "coupon_redemption_master"
        constraints = [
            models.UniqueConstraint(
                fields=["coupon", "organisation"],
                name="unique_coupon_redemption_per_org",
            )
        ]


class NotificationMaster(models.Model):
    """A workspace notification, optionally addressed to one user."""

    KIND_INFO = "info"
    KIND_SUCCESS = "success"
    KIND_WARNING = "warning"
    KIND_CHOICES = [
        (KIND_INFO, "Information"),
        (KIND_SUCCESS, "Success"),
        (KIND_WARNING, "Warning"),
    ]

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    recipient = models.ForeignKey(
        "main.UserMaster",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="workspace_notifications",
    )
    title = models.CharField(max_length=160)
    message = models.CharField(max_length=300, blank=True)
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=KIND_INFO)
    link = models.CharField(max_length=300, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notification_master"
        indexes = [models.Index(fields=["organisation", "recipient", "-created_at", "-id"],
                                name="minty_notice_feed_idx")]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organisation.organisation_id}: {self.title}"


class PaymentGatewayMaster(models.Model):
    provider_name = models.CharField(max_length=80)
    environment = models.CharField(
        max_length=20,
        choices=[("test", "Test"), ("live", "Live")],
        default="test",
    )
    credentials_encrypted = models.TextField(blank=True)
    is_enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payment_gateway_master"

    def __str__(self):
        return f"{self.provider_name} ({self.environment})"


class OutletSettingsMaster(models.Model):
    """
    Outlet-specific display and regional preferences.
    Outlet profile information is stored in OutletMaster.
    """

    DATE_FORMAT_CHOICES = [
        ("DD/MM/YYYY", "DD/MM/YYYY"),
        ("MM/DD/YYYY", "MM/DD/YYYY"),
        ("YYYY-MM-DD", "YYYY-MM-DD"),
    ]

    CURRENCY_CHOICES = [
        ("INR", "INR - Indian Rupee (₹)"),
        ("USD", "USD - US Dollar ($)"),
        ("EUR", "EUR - Euro (€)"),
        ("GBP", "GBP - British Pound (£)"),
    ]

    outlet = models.OneToOneField(
        OutletMaster,
        on_delete=models.CASCADE,
        related_name="store_settings",
    )

    display_name = models.CharField(max_length=180, blank=True)

    currency = models.CharField(
        max_length=3,
        choices=CURRENCY_CHOICES,
        default="INR",
    )

    timezone = models.CharField(
        max_length=64,
        default="Asia/Kolkata",
    )

    date_format = models.CharField(
        max_length=20,
        choices=DATE_FORMAT_CHOICES,
        default="DD/MM/YYYY",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "outlet_settings_master"
        verbose_name = "Outlet Setting"
        verbose_name_plural = "Outlet Settings"

    def __str__(self):
        return f"Outlet settings - {self.outlet.name}"


# =========================================================
# GST & TAX MANAGEMENT
# =========================================================


class GSTRegistrationMaster(models.Model):
    """
    Stores GST registrations belonging to an organisation.
    One organisation can have multiple GST registrations.
    """

    TYPE_REGULAR = "regular"
    TYPE_COMPOSITION = "composition"

    REGISTRATION_TYPE_CHOICES = [
        (TYPE_REGULAR, "Regular"),
        (TYPE_COMPOSITION, "Composition"),
    ]

    STATUS_ACTIVE = "active"
    STATUS_SUSPENDED = "suspended"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Active"),
        (STATUS_SUSPENDED, "Suspended"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="gst_registrations",
    )

    gstin = models.CharField(
        max_length=15,
        unique=True,
        validators=[
            RegexValidator(
                regex=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][A-Z0-9]Z[A-Z0-9]$",
                message="Enter a valid 15-character GSTIN format.",
            )
        ],
    )

    legal_name = models.CharField(max_length=180)
    trade_name = models.CharField(max_length=180, blank=True)

    registration_type = models.CharField(
        max_length=20,
        choices=REGISTRATION_TYPE_CHOICES,
        default=TYPE_REGULAR,
    )

    registration_date = models.DateField(null=True, blank=True)

    state_name = models.CharField(max_length=80)

    registered_address = models.TextField(blank=True)
    pincode = models.CharField(max_length=10, blank=True)

    email = models.EmailField(blank=True)
    contact_number = models.CharField(max_length=20, blank=True)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "gst_registration_master"
        ordering = ["legal_name"]
        indexes = [
            models.Index(
                fields=["organisation", "status"],
                name="gst_org_status_idx",
            ),
        ]

    @property
    def state_code(self):
        """The first two GSTIN characters represent the state code."""
        return self.gstin[:2]

    @property
    def pan_number(self):
        """PAN is embedded in GSTIN characters 3 to 12."""
        return self.gstin[2:12]

    def __str__(self):
        return f"{self.legal_name} - {self.gstin}"


class OutletGSTRegistrationMaster(models.Model):
    """
    Assigns GST registrations to outlets.

    The default GST registration is stored directly
    on OutletMaster to guarantee one default per outlet.
    """

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="outlet_gst_assignments",
    )

    outlet = models.ForeignKey(
        OutletMaster,
        on_delete=models.CASCADE,
        related_name="gst_registrations",
    )

    gst_registration = models.ForeignKey(
        GSTRegistrationMaster,
        on_delete=models.PROTECT,
        related_name="outlet_assignments",
    )

    is_active = models.BooleanField(default=True)

    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "outlet_gst_registration_master"
        constraints = [
            models.UniqueConstraint(
                fields=["outlet", "gst_registration"],
                name="unique_outlet_gst_registration",
            ),
        ]

    def clean(self):
        super().clean()

        if (
            self.outlet_id
            and self.organisation_id
            and self.outlet.organisation_id != self.organisation_id
        ):
            raise ValidationError(
                "The selected outlet does not belong to this organisation."
            )

        if (
            self.gst_registration_id
            and self.organisation_id
            and self.gst_registration.organisation_id != self.organisation_id
        ):
            raise ValidationError(
                "The GST registration does not belong to this organisation."
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.outlet.name} - {self.gst_registration.gstin}"


class OrganisationGSTSettingsMaster(models.Model):
    """
    Simple organisation-level GST and billing preferences.
    Registration defaults are managed separately for each outlet.
    """

    MODE_GST = "gst"
    MODE_NON_GST = "non_gst"

    BILLING_MODE_CHOICES = [
        (MODE_GST, "GST Billing"),
        (MODE_NON_GST, "Non-GST Billing"),
    ]

    PRICE_INCLUSIVE = "inclusive"
    PRICE_EXCLUSIVE = "exclusive"

    PRICE_MODE_CHOICES = [
        (PRICE_INCLUSIVE, "Tax Inclusive"),
        (PRICE_EXCLUSIVE, "Tax Exclusive"),
    ]

    organisation = models.OneToOneField(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="gst_settings",
    )

    enable_gst_billing = models.BooleanField(default=True)
    enable_non_gst_billing = models.BooleanField(default=True)

    default_billing_mode = models.CharField(
        max_length=10,
        choices=BILLING_MODE_CHOICES,
        default=MODE_GST,
    )

    price_mode = models.CharField(
        max_length=12,
        choices=PRICE_MODE_CHOICES,
        default=PRICE_EXCLUSIVE,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organisation_gst_settings_master"

    def clean(self):
        super().clean()

        if (
            self.default_billing_mode == self.MODE_GST
            and not self.enable_gst_billing
        ):
            raise ValidationError(
                "GST billing must be enabled to use it as the default."
            )

        if (
            self.default_billing_mode == self.MODE_NON_GST
            and not self.enable_non_gst_billing
        ):
            raise ValidationError(
                "Non-GST billing must be enabled to use it as the default."
            )

        if not self.enable_gst_billing and not self.enable_non_gst_billing:
            raise ValidationError(
                "At least one billing mode must be enabled."
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"GST settings - {self.organisation.name}"


class HsnSacMaster(models.Model):
    """
    Centrally maintained HSN/SAC reference catalogue.
    Organisation users do not manage this catalogue.
    """

    TYPE_GOODS = "goods"
    TYPE_SERVICES = "services"

    CLASSIFICATION_CHOICES = [
        (TYPE_GOODS, "Goods"),
        (TYPE_SERVICES, "Services"),
    ]

    code = models.CharField(
        max_length=8,
        unique=True,
        db_index=True,
    )

    classification_type = models.CharField(
        max_length=10,
        choices=CLASSIFICATION_CHOICES,
    )

    description = models.CharField(max_length=500)

    # Search terms used by Minty's automatic suggestion engine.
    # Example: ["cotton shirt", "t-shirt", "knitted apparel"]
    search_keywords = models.JSONField(default=list, blank=True)

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "hsn_sac_master"
        ordering = ["code"]
        indexes = [
            models.Index(
                fields=["classification_type", "is_active"],
                name="hsn_type_active_idx",
            ),
        ]

    def __str__(self):
        return f"{self.code} - {self.description}"


class HsnSacTaxRateMaster(models.Model):
    """
    Effective-dated GST treatment for an HSN/SAC classification.

    Rates are maintained centrally by Minty.
    CGST/SGST/IGST components are calculated by the tax engine.

    Active rows for one classification must not overlap in time:
    close the previous row (set effective_until) before adding a new one.
    """

    TREATMENT_TAXABLE = "taxable"
    TREATMENT_EXEMPT = "exempt"
    TREATMENT_NIL_RATED = "nil_rated"
    TREATMENT_NON_GST = "non_gst"

    TREATMENT_CHOICES = [
        (TREATMENT_TAXABLE, "Taxable"),
        (TREATMENT_EXEMPT, "Exempt"),
        (TREATMENT_NIL_RATED, "Nil Rated"),
        (TREATMENT_NON_GST, "Non-GST Supply"),
    ]

    hsn_sac = models.ForeignKey(
        HsnSacMaster,
        on_delete=models.PROTECT,
        related_name="tax_rates",
    )

    tax_treatment = models.CharField(
        max_length=15,
        choices=TREATMENT_CHOICES,
        default=TREATMENT_TAXABLE,
    )

    gst_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
    )

    cess_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("1000.00")),
        ],
    )

    effective_from = models.DateField()
    effective_until = models.DateField(null=True, blank=True)

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hsn_sac_tax_rate_master"
        ordering = ["-effective_from"]
        constraints = [
            models.UniqueConstraint(
                fields=["hsn_sac", "effective_from"],
                name="unique_hsn_rate_effective_date",
            ),
        ]
        indexes = [
            models.Index(
                fields=["hsn_sac", "is_active", "effective_from"],
                name="hsn_rate_lookup_idx",
            ),
        ]

    def clean(self):
        super().clean()

        if not self.effective_from:
            return

        if self.effective_until and self.effective_until < self.effective_from:
            raise ValidationError(
                "Effective until cannot be earlier than effective from."
            )

        if self.tax_treatment != self.TREATMENT_TAXABLE:
            if self.gst_rate != 0 or self.cess_rate != 0:
                raise ValidationError(
                    "Non-taxable treatments must have zero GST and cess rates."
                )

        # Prevent overlapping effective ranges for the same classification.
        if self.hsn_sac_id and self.is_active:
            others = HsnSacTaxRateMaster.objects.filter(
                hsn_sac_id=self.hsn_sac_id,
                is_active=True,
            )

            if self.pk:
                others = others.exclude(pk=self.pk)

            if self.effective_until:
                others = others.filter(effective_from__lte=self.effective_until)

            others = others.filter(
                Q(effective_until__isnull=True)
                | Q(effective_until__gte=self.effective_from)
            )

            if others.exists():
                raise ValidationError(
                    "This effective period overlaps another active rate for the "
                    "same HSN/SAC. Close the previous rate first."
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.hsn_sac.code} - {self.gst_rate}% GST"


# =========================================================
# PRINT SETTINGS
# =========================================================


MAX_PRINT_LOGO_BYTES = 200 * 1024
MAX_PRINT_LOGO_PIXELS = 12_000_000


def validate_print_logo_size(value):
    if value and not getattr(value, "_committed", False) and value.size > MAX_PRINT_LOGO_BYTES:
        raise ValidationError("Logo size cannot exceed 200 KB.")


def read_print_logo(value):
    from PIL import Image, ImageOps
    validate_print_logo_size(value)
    FileExtensionValidator(allowed_extensions=["webp"])(value)
    try:
        value.seek(0)
        with Image.open(value, formats=("WEBP",)) as image:
            if image.width * image.height > MAX_PRINT_LOGO_PIXELS:
                raise ValidationError("Logo dimensions are too large.")
            return ImageOps.exif_transpose(image)
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValidationError("Upload a readable WebP logo.") from error
    finally:
        value.seek(0)


def validate_print_logo(value):
    # Previously stored logos remain valid when editing other preferences.
    if value and not getattr(value, "_committed", False):
        read_print_logo(value).close()


PRINT_LOGO_VALIDATORS = [validate_print_logo]


class OrganisationPrintSettingsMaster(models.Model):
    """
    Default printing configuration for an organisation.
    Outlets inherit these settings unless they override them.
    """

    BILL_TYPE_CHOICES = [
        ("thermal", "Thermal"),
        ("regular", "Regular"),
    ]

    PAPER_SIZE_CHOICES = [
        ("58mm", "58mm"),
        ("80mm", "80mm"),
        ("A4", "A4"),
        ("A5", "A5"),
    ]

    TEMPLATE_CHOICES = [
        ("simple", "Simple"),
        ("classic", "Classic"),
        ("professional", "Professional"),
    ]

    PRINT_METHOD_CHOICES = [
        ("browser", "Browser"),
        ("automatic", "Automatic"),
    ]

    organisation = models.OneToOneField(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="print_settings",
    )

    # Bill layout
    bill_type = models.CharField(
        max_length=10,
        choices=BILL_TYPE_CHOICES,
        default="thermal",
    )

    paper_size = models.CharField(
        max_length=10,
        choices=PAPER_SIZE_CHOICES,
        default="80mm",
    )

    template_style = models.CharField(
        max_length=20,
        choices=TEMPLATE_CHOICES,
        default="simple",
    )

    # Branding
    logo = models.ImageField(
        upload_to="print/logos/",
        blank=True,
        validators=PRINT_LOGO_VALIDATORS,
    )

    header_message = models.CharField(
        max_length=80,
        default="Welcome to our store",
        blank=True,
    )

    footer_message = models.CharField(
        max_length=100,
        default="Thank you for visiting us!",
        blank=True,
    )

    # Receipt display options
    show_address = models.BooleanField(default=True)
    show_gstin = models.BooleanField(default=False)
    show_customer = models.BooleanField(default=True)
    show_tax = models.BooleanField(default=True)

    # Printer settings
    print_method = models.CharField(
        max_length=12,
        choices=PRINT_METHOD_CHOICES,
        default="browser",
    )

    printer_name = models.CharField(max_length=150, blank=True)

    # Print preferences
    auto_print_bill = models.BooleanField(default=False)
    auto_print_kot = models.BooleanField(default=False)

    number_of_copies = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )

    allow_reprint = models.BooleanField(default=False)
    duplicate_watermark = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organisation_print_settings_master"
        verbose_name = "Organisation Print Setting"
        verbose_name_plural = "Organisation Print Settings"

    def __str__(self):
        return f"Print settings - {self.organisation.name}"


class OutletPrintSettingsMaster(models.Model):
    """
    Outlet-specific printing overrides.

    NULL values inherit the corresponding organisation setting.
    A separate flag allows an outlet to hide an inherited logo.
    """

    BILL_TYPE_CHOICES = OrganisationPrintSettingsMaster.BILL_TYPE_CHOICES
    PAPER_SIZE_CHOICES = OrganisationPrintSettingsMaster.PAPER_SIZE_CHOICES
    TEMPLATE_CHOICES = OrganisationPrintSettingsMaster.TEMPLATE_CHOICES
    PRINT_METHOD_CHOICES = OrganisationPrintSettingsMaster.PRINT_METHOD_CHOICES

    outlet = models.OneToOneField(
        OutletMaster,
        on_delete=models.CASCADE,
        related_name="print_settings",
    )

    # Bill layout overrides
    bill_type = models.CharField(
        max_length=10,
        choices=BILL_TYPE_CHOICES,
        null=True,
        blank=True,
    )

    paper_size = models.CharField(
        max_length=10,
        choices=PAPER_SIZE_CHOICES,
        null=True,
        blank=True,
    )

    template_style = models.CharField(
        max_length=20,
        choices=TEMPLATE_CHOICES,
        null=True,
        blank=True,
    )

    # Branding overrides
    logo = models.ImageField(
        upload_to="print/logos/",
        blank=True,
        validators=PRINT_LOGO_VALIDATORS,
    )

    remove_organisation_logo = models.BooleanField(default=False)

    header_message = models.CharField(max_length=80, null=True, blank=True)
    footer_message = models.CharField(max_length=100, null=True, blank=True)

    # Receipt display overrides
    show_address = models.BooleanField(null=True, blank=True)
    show_gstin = models.BooleanField(null=True, blank=True)
    show_customer = models.BooleanField(null=True, blank=True)
    show_tax = models.BooleanField(null=True, blank=True)

    # Printer overrides
    print_method = models.CharField(
        max_length=12,
        choices=PRINT_METHOD_CHOICES,
        null=True,
        blank=True,
    )

    printer_name = models.CharField(max_length=150, null=True, blank=True)

    # Print preference overrides
    auto_print_bill = models.BooleanField(null=True, blank=True)
    auto_print_kot = models.BooleanField(null=True, blank=True)

    number_of_copies = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )

    allow_reprint = models.BooleanField(null=True, blank=True)
    duplicate_watermark = models.BooleanField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "outlet_print_settings_master"
        verbose_name = "Outlet Print Setting"
        verbose_name_plural = "Outlet Print Settings"

    def __str__(self):
        return f"Print settings - {self.outlet.name}"


# =========================================================
# PAYMENT TYPES
# =========================================================


class OrganisationPaymentTypeMaster(models.Model):

    UPI_ID_MAX_LENGTH = 100
    upi_id_validator = RegexValidator(
        regex=r"\A[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*\Z",
        message="Enter a valid UPI ID, such as yourshop@okaxis.",
    )

    CATEGORY_CASH = "cash"
    CATEGORY_UPI = "upi"
    CATEGORY_CARD = "card"
    CATEGORY_BANK = "bank"
    CATEGORY_CHEQUE = "cheque"
    CATEGORY_WALLET = "wallet"
    CATEGORY_VOUCHER = "voucher"
    CATEGORY_OTHER = "other"

    CATEGORY_CHOICES = [
        (CATEGORY_CASH, "Cash"),
        (CATEGORY_UPI, "UPI"),
        (CATEGORY_CARD, "Card"),
        (CATEGORY_BANK, "Bank Transfer"),
        (CATEGORY_CHEQUE, "Cheque"),
        (CATEGORY_WALLET, "Wallet"),
        (CATEGORY_VOUCHER, "Gift Voucher"),
        (CATEGORY_OTHER, "Other"),
    ]

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="payment_types",
    )

    name = models.CharField(max_length=80)

    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
    )

    upi_id = models.CharField(
        max_length=UPI_ID_MAX_LENGTH,
        blank=True,
        default="",
        validators=[upi_id_validator],
    )

    is_active = models.BooleanField(default=True)

    display_order = models.PositiveSmallIntegerField(default=0)

    is_system = models.BooleanField(
        default=False,
        help_text="Identifies payment methods created by Minty defaults.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organisation_payment_type_master"
        ordering = ["display_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "name"],
                name="unique_payment_type_name_per_org",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organisation", "is_active"],
                name="payment_type_org_active_idx",
            ),
        ]

    def __str__(self):
        return f"{self.organisation.name} - {self.name}"


# =========================================================
# MENU / ITEMS
# =========================================================


class MenuCategoryMaster(models.Model):
    """
    Organisation-level menu categories.
    Shared across all outlets belonging to the organisation.
    """

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="menu_categories",
    )

    name = models.CharField(max_length=120)

    # A suggestion only. Items retain their independently confirmed rate.
    suggested_classification = models.ForeignKey(
        HsnSacMaster, null=True, blank=True, editable=False,
        on_delete=models.PROTECT, related_name="+",
    )

    slug = models.SlugField(
        max_length=140,
        blank=True,
        editable=False,
    )

    is_active = models.BooleanField(default=True)

    display_order = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "menu_category_master"
        ordering = ["display_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "name"],
                name="uniq_menu_cat_org_name",
            ),
            models.UniqueConstraint(
                fields=["organisation", "slug"],
                name="uniq_menu_cat_org_slug",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organisation", "is_active"],
                name="menu_cat_org_active_idx",
            ),
        ]
        verbose_name = "Menu Category"
        verbose_name_plural = "Menu Categories"

    def save(self, *args, **kwargs):
        self.name = self.name.strip()

        base_slug = slugify(self.name) or "category"
        slug = base_slug

        queryset = MenuCategoryMaster.objects.filter(
            organisation_id=self.organisation_id
        )

        if self.pk:
            queryset = queryset.exclude(pk=self.pk)

        counter = 2

        while queryset.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        self.slug = slug

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.organisation.name} - {self.name}"


class MenuItemMaster(models.Model):
    """
    Organisation-level item catalogue.
    Items are shared across all outlets of an organisation.
    The selected image is stored as a remote URL, not as a local file.
    """

    STOCK_UNIT_CHOICES = [
        ("unit", "Unit"),
        ("piece", "Piece"),
        ("kg", "Kilogram (kg)"),
        ("g", "Gram (g)"),
        ("litre", "Litre"),
        ("ml", "Millilitre (ml)"),
    ]

    organisation = models.ForeignKey(
        OrganisationMaster,
        on_delete=models.CASCADE,
        related_name="menu_items",
    )

    category = models.ForeignKey(
        MenuCategoryMaster,
        on_delete=models.PROTECT,
        related_name="items",
    )

    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    # NULL permits multiple items without identifiers on MySQL.
    sku = models.CharField(max_length=64, null=True, blank=True)
    barcode = models.CharField(max_length=64, null=True, blank=True)

    # Organisation's default selling price
    selling_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )

    # Remote image URL: no image file is stored on the server.
    image_url = models.URLField(max_length=1000, blank=True)

    # Image attribution and source information
    image_source_url = models.URLField(max_length=1000, blank=True)
    image_creator = models.CharField(max_length=255, blank=True)
    image_creator_url = models.URLField(max_length=1000, blank=True)
    image_license = models.CharField(max_length=80, blank=True)
    image_license_url = models.URLField(max_length=1000, blank=True)

    # GST configuration
    apply_gst = models.BooleanField(
        default=False,
        help_text="Apply GST to this item.",
    )

    hsn_sac_tax_rate = models.ForeignKey(
        HsnSacTaxRateMaster,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="menu_items",
        help_text="Select the applicable HSN/SAC tax rate.",
    )

    # Item-level packaging override.
    # NULL = use category packaging charge.
    # 0.00 = no packaging charge for this item.
    # Item-level packaging charge for takeaway and delivery.
    packaging_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Packaging charge per item. Enter 0 if not applicable.",
    )

    # Optional outlet-wise inventory tracking.
    # Existing items remain untracked by default.
    track_inventory = models.BooleanField(
        default=False,
        help_text="Enable stock tracking for this item.",
    )

    stock_unit = models.CharField(
        max_length=20,
        choices=STOCK_UNIT_CHOICES,
        default="unit",
    )

    is_active = models.BooleanField(default=True)
    display_order = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "menu_item_master"
        ordering = ["display_order", "name"]
        constraints = [
            models.UniqueConstraint(fields=["organisation", "sku"], name="uniq_item_org_sku"),
            models.UniqueConstraint(fields=["organisation", "barcode"], name="uniq_item_org_barcode"),
            models.UniqueConstraint(
                fields=["organisation", "name"],
                name="uniq_menu_item_org_name",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organisation", "is_active"],
                name="menu_item_org_active_idx",
            ),
            models.Index(
                fields=["organisation", "category"],
                name="menu_item_org_category_idx",
            ),
        ]
        verbose_name = "Menu Item"
        verbose_name_plural = "Menu Items"

    def clean(self):
        super().clean()
        self.sku = (self.sku or "").strip().upper() or None
        self.barcode = (self.barcode or "").strip().upper() or None
        for field in ("sku", "barcode"):
            value = getattr(self, field)
            if value and not re.fullmatch(r"[A-Z0-9._/+-]{1,64}", value):
                raise ValidationError({field: "Use 1–64 letters, digits or . _ / + -"})

        if (
            self.category_id
            and self.organisation_id
            and self.category.organisation_id != self.organisation_id
        ):
            raise ValidationError({
                "category": "This category does not belong to this organisation."
            })

        if self.apply_gst and not self.hsn_sac_tax_rate_id:
            raise ValidationError({
                "hsn_sac_tax_rate": "Select an HSN/SAC tax rate when GST is enabled."
            })

        if not self.apply_gst and self.hsn_sac_tax_rate_id:
            raise ValidationError({
                "hsn_sac_tax_rate": "Remove the HSN/SAC rate when GST is not applied."
            })

    def save(self, *args, **kwargs):
        self.sku = (self.sku or "").strip().upper() or None
        self.barcode = (self.barcode or "").strip().upper() or None
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.organisation.name} - {self.name}"


class MenuItemOutletPriceMaster(models.Model):
    """
    Optional outlet-specific selling price.

    - Items are shared across all outlets of an organisation.
    - If an outlet has an override, that price is used.
    - Otherwise, the organisation's default item price is used.
    - Each item can have only one price override per outlet.
    """

    item = models.ForeignKey(
        MenuItemMaster,
        on_delete=models.CASCADE,
        related_name="outlet_prices",
    )

    outlet = models.ForeignKey(
        OutletMaster,
        on_delete=models.CASCADE,
        related_name="item_prices",
    )

    selling_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Selling price for this item at this outlet.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "menu_item_outlet_price_master"
        ordering = ["outlet__name", "item__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["item", "outlet"],
                name="uniq_menu_item_outlet_price",
            ),
        ]
        indexes = [
            models.Index(
                fields=["outlet", "item"],
                name="menu_item_outlet_idx",
            ),
        ]
        verbose_name = "Outlet Item Price"
        verbose_name_plural = "Outlet Item Prices"

    def clean(self):
        super().clean()

        if self.item_id and self.outlet_id:
            if self.item.organisation_id != self.outlet.organisation_id:
                raise ValidationError({
                    "outlet": (
                        "This outlet does not belong to the "
                        "item's organisation."
                    )
                })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.item.name} - {self.outlet.name} (₹{self.selling_price})"


class MenuItemHsnSacVerificationMaster(models.Model):
    """
    Audit history of HSN/SAC classifications confirmed by organisation users.

    The central HSN/SAC catalogue remains managed by Minty.
    This model records the organisation user's classification decision.
    """

    SOURCE_SUGGESTION = "suggestion"
    SOURCE_MANUAL = "manual"

    SOURCE_CHOICES = [
        (SOURCE_SUGGESTION, "Suggested search"),
        (SOURCE_MANUAL, "Manual selection"),
    ]

    item = models.ForeignKey(
        "main.MenuItemMaster",
        on_delete=models.CASCADE,
        related_name="hsn_sac_verifications",
    )

    tax_rate = models.ForeignKey(
        "main.HsnSacTaxRateMaster",
        on_delete=models.PROTECT,
        related_name="item_verifications",
    )

    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="hsn_sac_verifications",
    )

    verified_at = models.DateTimeField(auto_now_add=True)

    search_term = models.CharField(max_length=500, blank=True)

    source = models.CharField(
        max_length=15,
        choices=SOURCE_CHOICES,
        default=SOURCE_SUGGESTION,
    )

    # Optional: not populated by the current item form.
    match_score = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "menu_item_hsn_sac_verification"
        ordering = ["-verified_at"]
        indexes = [
            models.Index(
                fields=["item", "-verified_at"],
                name="item_hsn_verify_idx",
            ),
        ]

    def clean(self):
        super().clean()

        if self.item_id and self.tax_rate_id:
            if self.item.hsn_sac_tax_rate_id != self.tax_rate_id:
                raise ValidationError(
                    "The verification must match the item's selected HSN/SAC rate."
                )

            if (
                not self.tax_rate.is_active
                or not self.tax_rate.hsn_sac.is_active
            ):
                raise ValidationError(
                    "The selected HSN/SAC classification is inactive."
                )

    def __str__(self):
        return (
            f"{self.item.name} - "
            f"{self.tax_rate.hsn_sac.code} - "
            f"{self.verified_by}"
        )


# =========================================================
# INVENTORY
# =========================================================


class InventoryStockBalanceMaster(models.Model):
    """
    Current stock quantity for one item at one outlet.
    A balance is created only when stock tracking is used.
    """

    item = models.ForeignKey(
        "main.MenuItemMaster",
        on_delete=models.PROTECT,
        related_name="stock_balances",
    )

    outlet = models.ForeignKey(
        "main.OutletMaster",
        on_delete=models.PROTECT,
        related_name="item_stock_balances",
    )

    quantity_on_hand = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        default=Decimal("0.000"),
        validators=[MinValueValidator(Decimal("0.000"))],
    )

    reorder_level = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.000"))],
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inventory_stock_balance_master"
        ordering = ["item__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["item", "outlet"],
                name="uniq_inventory_item_outlet",
            ),
            models.CheckConstraint(
                condition=models.Q(quantity_on_hand__gte=0),
                name="inventory_balance_nonnegative",
            ),
        ]
        indexes = [
            models.Index(
                fields=["outlet", "item"],
                name="inventory_outlet_item_idx",
            ),
        ]

    def clean(self):
        super().clean()

        if (
            self.item_id
            and self.outlet_id
            and self.item.organisation_id != self.outlet.organisation_id
        ):
            raise ValidationError(
                {"outlet": "The outlet and item must belong to the same organisation."}
            )

        if self.item_id and not self.item.track_inventory:
            raise ValidationError(
                {"item": "Stock tracking is not enabled for this item."}
            )

    def __str__(self):
        return f"{self.item.name} - {self.outlet.name}: {self.quantity_on_hand}"


class InventoryStockMovementMaster(models.Model):
    """
    Immutable stock movement ledger.

    quantity is always positive.
    The movement type determines whether stock increases or decreases.
    Rows cannot be edited or deleted through the ORM instance methods.
    """

    OPENING = "opening"
    STOCK_IN = "stock_in"
    STOCK_OUT = "stock_out"
    SALE = "sale"
    ADJUSTMENT_IN = "adjustment_in"
    ADJUSTMENT_OUT = "adjustment_out"
    TRANSFER_IN = "transfer_in"
    TRANSFER_OUT = "transfer_out"
    RETURN_IN = "return_in"
    WASTAGE = "wastage"

    MOVEMENT_CHOICES = [
        (OPENING, "Opening stock"),
        (STOCK_IN, "Stock in"),
        (STOCK_OUT, "Stock out"),
        (SALE, "POS sale"),
        (ADJUSTMENT_IN, "Adjustment increase"),
        (ADJUSTMENT_OUT, "Adjustment decrease"),
        (TRANSFER_IN, "Transfer in"),
        (TRANSFER_OUT, "Transfer out"),
        (RETURN_IN, "Customer return"),
        (WASTAGE, "Wastage"),
    ]

    item = models.ForeignKey(
        "main.MenuItemMaster",
        on_delete=models.PROTECT,
        related_name="stock_movements",
    )

    outlet = models.ForeignKey(
        "main.OutletMaster",
        on_delete=models.PROTECT,
        related_name="stock_movements",
    )

    movement_type = models.CharField(
        max_length=20,
        choices=MOVEMENT_CHOICES,
    )

    quantity = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )

    balance_before = models.DecimalField(max_digits=14, decimal_places=3)
    balance_after = models.DecimalField(max_digits=14, decimal_places=3)

    transfer_reference = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
    )

    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_stock_movements",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_stock_movement_master"
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name="inventory_movement_qty_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(balance_before__gte=0)
                & models.Q(balance_after__gte=0),
                name="inventory_movement_balance_nonneg",
            ),
        ]
        indexes = [
            models.Index(
                fields=["outlet", "item", "-created_at"],
                name="inventory_movement_lookup_idx",
            ),
        ]

    def clean(self):
        super().clean()

        if (
            self.item_id
            and self.outlet_id
            and self.item.organisation_id != self.outlet.organisation_id
        ):
            raise ValidationError(
                "The item and outlet must belong to the same organisation."
            )

        if self.balance_before is not None and self.balance_before < 0:
            raise ValidationError("Stock balance cannot be negative.")

        if self.balance_after is not None and self.balance_after < 0:
            raise ValidationError("Stock balance cannot be negative.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Stock movements are immutable and cannot be edited.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Stock movements are immutable and cannot be deleted.")

    def __str__(self):
        return (
            f"{self.get_movement_type_display()} - "
            f"{self.item.name} - {self.quantity}"
        )


# =========================================================
# ORGANISATION COUPONS
# =========================================================


class CouponMaster(models.Model):
    """An organisation-owned coupon campaign."""

    DISCOUNT_PERCENTAGE = "percentage"
    DISCOUNT_FIXED = "fixed"
    DISCOUNT_CHOICES = [
        (DISCOUNT_PERCENTAGE, "Percentage"),
        (DISCOUNT_FIXED, "Fixed amount"),
    ]

    SCOPE_ALL = "all"
    SCOPE_CATEGORIES = "categories"
    SCOPE_ITEMS = "items"
    ITEM_SCOPE_CHOICES = [
        (SCOPE_ALL, "All items"),
        (SCOPE_CATEGORIES, "Selected categories"),
        (SCOPE_ITEMS, "Selected items"),
    ]

    organisation = models.ForeignKey(
        "main.OrganisationMaster",
        on_delete=models.CASCADE,
        related_name="coupons",
    )
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=250, blank=True)

    discount_type = models.CharField(
        max_length=12,
        choices=DISCOUNT_CHOICES,
        default=DISCOUNT_PERCENTAGE,
    )
    discount_value = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    max_discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Optional maximum discount for percentage coupons.",
    )
    minimum_bill_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )

    total_redemption_limit = models.PositiveIntegerField(null=True, blank=True)
    per_customer_limit = models.PositiveIntegerField(default=1, null=True, blank=True)
    recommend_in_pos = models.BooleanField(default=False)
    first_order_only = models.BooleanField(default=False)

    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()
    is_active = models.BooleanField(default=True)

    # Empty applicable_outlets means all outlets in this organisation.
    applicable_outlets = models.ManyToManyField(
        "main.OutletMaster",
        blank=True,
        related_name="available_coupons",
    )
    item_scope = models.CharField(
        max_length=12,
        choices=ITEM_SCOPE_CHOICES,
        default=SCOPE_ALL,
    )
    applicable_categories = models.ManyToManyField(
        "main.MenuCategoryMaster",
        blank=True,
        related_name="applicable_coupons",
    )
    applicable_items = models.ManyToManyField(
        "main.MenuItemMaster",
        blank=True,
        related_name="applicable_coupons",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_organisation_coupons",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organisation_coupon_master"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organisation", "is_active"],
                name="org_coupon_active_idx",
            ),
            models.Index(
                fields=["organisation", "valid_until"],
                name="org_coupon_valid_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(per_customer_limit__isnull=True) | Q(per_customer_limit__gte=1),
                name="org_coupon_customer_limit_gte1",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}

        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            errors["valid_until"] = "Valid until must be later than valid from."

        if self.discount_type == self.DISCOUNT_PERCENTAGE:
            if self.discount_value is not None and self.discount_value > Decimal("100.00"):
                errors["discount_value"] = "Percentage discount cannot exceed 100%."
        elif self.discount_type == self.DISCOUNT_FIXED and self.max_discount is not None:
            errors["max_discount"] = "Maximum discount is only used for percentage coupons."

        if self.discount_value is not None and self.discount_value <= 0:
            errors["discount_value"] = "Discount value must be greater than zero."

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.name} ({self.organisation.organisation_id})"

    @property
    def redemption_count(self):
        return CouponRedemptionMaster.objects.filter(
            coupon_code__coupon=self,
            status=CouponRedemptionMaster.STATUS_REDEEMED,
        ).count()


class CouponCodeMaster(models.Model):
    """One manually entered or generated code belonging to a coupon."""

    organisation = models.ForeignKey(
        "main.OrganisationMaster",
        on_delete=models.CASCADE,
        related_name="coupon_codes",
    )
    coupon = models.ForeignKey(
        CouponMaster,
        on_delete=models.CASCADE,
        related_name="codes",
    )
    code = models.CharField(max_length=24)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "coupon_code_master"
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "code"],
                name="unique_coupon_code_per_org",
            ),
        ]
        indexes = [
            models.Index(fields=["code", "is_active"], name="coupon_code_lookup_idx"),
        ]

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,24}", self.code):
            raise ValidationError({
                "code": "Use 3–24 letters, numbers, hyphens or underscores."
            })
        if self.coupon_id and self.organisation_id:
            if self.coupon.organisation_id != self.organisation_id:
                raise ValidationError({
                    "organisation": "The code and coupon must belong to the same organisation."
                })

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code


class CouponRedemptionMaster(models.Model):
    """Immutable-ish audit ledger for coupon usage and reversals."""

    STATUS_REDEEMED = "redeemed"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_REDEEMED, "Redeemed"),
        (STATUS_REVERSED, "Reversed"),
    ]

    coupon_code = models.ForeignKey(
        CouponCodeMaster,
        on_delete=models.PROTECT,
        related_name="redemptions",
    )
    organisation = models.ForeignKey(
        "main.OrganisationMaster",
        on_delete=models.CASCADE,
        related_name="coupon_redemptions",
    )
    outlet = models.ForeignKey(
        "main.OutletMaster",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="coupon_redemptions",
    )
    # Customer and bill models are not present in the supplied models.py.
    # Store stable external references until those models are introduced.
    customer_reference = models.CharField(max_length=40, blank=True, db_index=True)
    bill_reference = models.CharField(max_length=80)
    bill_subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(
        max_length=12,
        choices=STATUS_CHOICES,
        default=STATUS_REDEEMED,
    )
    redeemed_at = models.DateTimeField(default=timezone.now)
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversal_reason = models.CharField(max_length=250, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coupon_redemptions_recorded",
    )

    class Meta:
        db_table = "organisation_coupon_redemption_master"
        ordering = ["-redeemed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "bill_reference"],
                name="unique_coupon_per_org_bill",
            ),
            models.CheckConstraint(
                condition=Q(discount_amount__gte=0),
                name="coupon_redemption_discount_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(bill_subtotal__gte=0),
                name="coupon_redemption_subtotal_nonnegative",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organisation", "status", "redeemed_at"],
                name="coupon_red_org_status_idx",
            ),
            models.Index(
                fields=["coupon_code", "status"],
                name="coupon_red_code_status_idx",
            ),
        ]

    @property
    def coupon(self):
        return self.coupon_code.coupon

    def clean(self):
        super().clean()
        if self.coupon_code_id and self.organisation_id:
            if self.coupon_code.coupon.organisation_id != self.organisation_id:
                raise ValidationError({
                    "organisation": "The coupon code does not belong to this organisation."
                })
        if self.outlet_id and self.organisation_id:
            if self.outlet.organisation_id != self.organisation_id:
                raise ValidationError({
                    "outlet": "The outlet does not belong to this organisation."
                })

    def __str__(self):
        return f"{self.coupon_code.code} - {self.bill_reference}"


# =========================================================
# POS FOUNDATION (no checkout writer in Phase 1)
# =========================================================


class CustomerMaster(models.Model):
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.PROTECT, related_name='customers')
    name = models.CharField(max_length=180, blank=True)
    phone_number = models.CharField(max_length=16)
    email = models.EmailField(blank=True)
    gstin = models.CharField(max_length=15, blank=True)
    address = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'customer_master'
        constraints = [models.UniqueConstraint(fields=['organisation', 'phone_number'], name='uniq_pos_customer_phone')]

    def __str__(self):
        return self.name or self.phone_number


class OrganisationPOSSettingsMaster(models.Model):
    organisation = models.OneToOneField(OrganisationMaster, on_delete=models.CASCADE, related_name='pos_settings')
    enable_dine_in = models.BooleanField(default=False)
    enable_takeaway = models.BooleanField(default=False)
    enable_delivery = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'organisation_pos_settings'


class OutletPOSSettingsMaster(models.Model):
    outlet = models.OneToOneField(OutletMaster, on_delete=models.CASCADE, related_name='pos_settings')
    # NULL inherits organisation setting.
    enable_dine_in = models.BooleanField(null=True, blank=True)
    enable_takeaway = models.BooleanField(null=True, blank=True)
    enable_delivery = models.BooleanField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'outlet_pos_settings'


class DiningTableMaster(models.Model):
    outlet = models.ForeignKey(OutletMaster, on_delete=models.PROTECT, related_name='dining_tables')
    name = models.CharField(max_length=60)
    floor = models.CharField(max_length=60, default='Ground floor')
    capacity = models.PositiveSmallIntegerField(default=4)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['outlet','name'], name='unique_outlet_table'), models.CheckConstraint(condition=Q(capacity__gte=1), name='table_capacity_positive')]

    def __str__(self):
        return self.name


class OrderMaster(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        HELD = 'held', 'Held'
        COMPLETED = 'completed', 'Completed'
        CANCELLED = 'cancelled', 'Cancelled'

    class Mode(models.TextChoices):
        WALK_IN = 'walk_in', 'Walk-in'
        DINE_IN = 'dine_in', 'Dine in'
        TAKEAWAY = 'takeaway', 'Takeaway'
        DELIVERY = 'delivery', 'Delivery'

    dining_table = models.ForeignKey(DiningTableMaster, null=True, blank=True, on_delete=models.PROTECT, related_name='orders')
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.PROTECT, related_name='orders')
    outlet = models.ForeignKey(OutletMaster, on_delete=models.PROTECT, related_name='orders')
    customer = models.ForeignKey(CustomerMaster, null=True, blank=True, on_delete=models.PROTECT, related_name='orders')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='pos_orders')
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    mode = models.CharField(max_length=16, choices=Mode.choices, default=Mode.WALK_IN)
    currency = models.CharField(max_length=3, default='INR')
    billing_mode = models.CharField(max_length=10, choices=OrganisationGSTSettingsMaster.BILLING_MODE_CHOICES, default='non_gst')
    price_mode = models.CharField(max_length=12, choices=OrganisationGSTSettingsMaster.PRICE_MODE_CHOICES, default='exclusive')
    gst_registration = models.ForeignKey(GSTRegistrationMaster, null=True, blank=True, on_delete=models.PROTECT)
    customer_snapshot = models.JSONField(default=dict, blank=True)
    seller_snapshot = models.JSONField(default=dict, blank=True)
    coupon_code = models.CharField(max_length=24, blank=True)
    note = models.TextField(blank=True)
    delivery_address = models.TextField(blank=True)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    packaging = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    gst_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cess_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Checkout service must set this once per successful request and compare payload on retries.
    idempotency_key = models.UUIDField(null=True, blank=True)
    checkout_fingerprint = models.CharField(max_length=64, blank=True)
    business_date = models.DateField(null=True, blank=True)
    order_number = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'pos_order_master'
        constraints = [
            models.UniqueConstraint(fields=['outlet', 'business_date', 'order_number'], name='uniq_pos_daily_order'),
            models.UniqueConstraint(fields=['organisation', 'idempotency_key'], name='uniq_pos_checkout_key'),
            models.CheckConstraint(condition=Q(subtotal__gte=0, packaging__gte=0, discount__gte=0, gst_amount__gte=0, cess_amount__gte=0, total__gte=0), name='pos_order_amounts_nonneg'),
        ]
        indexes = [
            models.Index(fields=["organisation", "outlet", "status", "created_at"], name="pos_order_scope_idx"),
            models.Index(fields=["organisation", "outlet", "status", "-completed_at"], name="pos_outlet_completed_idx"),
            models.Index(fields=["organisation", "status", "-completed_at"], name="pos_org_completed_idx"),
        ]

    def clean(self):
        super().clean()
        if self.dining_table_id and self.dining_table.outlet_id != self.outlet_id:
            raise ValidationError({'dining_table': 'Table belongs to another outlet.'})
        for field in ('outlet', 'customer', 'gst_registration'):
            if getattr(self, field + '_id') and getattr(self, field).organisation_id != self.organisation_id:
                raise ValidationError({field: 'Must belong to the order organisation.'})

    def __str__(self):
        return str(self.public_id)


class OrderSequenceMaster(models.Model):
    outlet = models.ForeignKey(OutletMaster, on_delete=models.PROTECT)
    business_date = models.DateField()
    last_number = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = 'pos_order_sequence_master'
        constraints = [models.UniqueConstraint(fields=['outlet', 'business_date'], name='uniq_pos_daily_sequence')]


class OrderItemMaster(models.Model):
    order = models.ForeignKey(OrderMaster, on_delete=models.PROTECT, related_name='lines')
    item = models.ForeignKey(MenuItemMaster, on_delete=models.PROTECT, related_name='order_lines')
    item_name = models.CharField(max_length=180)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    stock_unit = models.CharField(max_length=20)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    hsn_sac_code = models.CharField(max_length=8, blank=True)
    tax_treatment = models.CharField(max_length=15, blank=True)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2)
    packaging = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    taxable_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    gst_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cess_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        db_table = 'pos_order_item_master'
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0, unit_price__gte=0, subtotal__gte=0, packaging__gte=0, discount__gte=0, taxable_value__gte=0, gst_amount__gte=0, cess_amount__gte=0, total__gte=0), name='pos_line_values_valid')]

    def clean(self):
        super().clean()
        if self.order_id and self.item_id and self.order.organisation_id != self.item.organisation_id:
            raise ValidationError({'item': 'Item belongs to another organisation.'})


class OrderPaymentMaster(models.Model):
    order = models.ForeignKey(OrderMaster, on_delete=models.PROTECT, related_name='payments')
    payment_type = models.ForeignKey(OrganisationPaymentTypeMaster, on_delete=models.PROTECT)
    method_name = models.CharField(max_length=80)
    method_category = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reference = models.CharField(max_length=150, blank=True)
    confirmation = models.OneToOneField(
        "PaymentConfirmation", null=True, blank=True, on_delete=models.PROTECT,
        related_name="order_payment",
    )
    cashier_confirmed_upi = models.BooleanField(default=False)
    cash_received = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    change_given = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'pos_order_payment_master'
        indexes = [models.Index(fields=["-created_at"], name="pos_payment_date_idx")]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name='pos_payment_positive'),
            models.CheckConstraint(
                condition=Q(cash_received__isnull=True, change_given__isnull=True) | Q(
                    method_category='cash', cash_received__isnull=False, change_given__isnull=False,
                    cash_received__gte=models.F('amount'), change_given=models.F('cash_received') - models.F('amount'),
                ), name='pos_payment_cash_values_valid'),
        ]

    def clean(self):
        super().clean()
        if self.order_id and self.payment_type_id and self.order.organisation_id != self.payment_type.organisation_id:
            raise ValidationError({'payment_type': 'Payment type belongs to another organisation.'})

    @property
    def verification_label(self):
        if self.confirmation_id:
            return "Provider verified"
        if self.method_category == "cash":
            return "Cash recorded"
        if self.cashier_confirmed_upi:
            return "Cashier confirmed"
        return "Legacy unverified"


class PaymentConfirmation(models.Model):
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.PROTECT)
    outlet = models.ForeignKey(OutletMaster, on_delete=models.PROTECT)
    payment_type = models.ForeignKey(OrganisationPaymentTypeMaster, on_delete=models.PROTECT)
    merchant = models.CharField(max_length=80)
    reference = models.CharField(max_length=150)
    order_id = models.UUIDField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["organisation", "outlet", "-received_at"], name="pay_confirm_scope_recent"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["merchant", "reference"], name="pay_confirm_merchant_ref"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="pay_confirm_amount_positive"),
        ]


class PaymentRefund(models.Model):
    confirmation = models.ForeignKey(PaymentConfirmation, on_delete=models.PROTECT, related_name="refunds")
    merchant = models.CharField(max_length=80)
    reference = models.CharField(max_length=150)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["merchant", "reference"], name="pay_refund_merchant_ref"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="pay_refund_amount_positive"),
        ]


class InvoiceSequenceMaster(models.Model):
    # A series key is assigned by the future invoice service; it must be unique
    # within the applicable registration/organisation and financial year.
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.PROTECT)
    series_key = models.CharField(max_length=80)
    financial_year = models.CharField(max_length=9)
    last_number = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = 'pos_invoice_sequence_master'
        constraints = [models.UniqueConstraint(fields=['organisation', 'series_key', 'financial_year'], name='uniq_pos_invoice_sequence')]


class InvoiceMaster(models.Model):
    order = models.OneToOneField(OrderMaster, on_delete=models.PROTECT, related_name='invoice')
    sequence = models.ForeignKey(InvoiceSequenceMaster, on_delete=models.PROTECT)
    number = models.CharField(max_length=16)
    issued_at = models.DateTimeField(default=timezone.now)
    print_requests = models.PositiveIntegerField(default=0)
    # Immutable invoice representation, including tax components and parties,
    # must be populated by the future invoice service.
    snapshot = models.JSONField(default=dict)

    class Meta:
        db_table = 'pos_invoice_master'
        indexes = [models.Index(fields=["-issued_at"], name="pos_invoice_date_idx")]
        constraints = [models.UniqueConstraint(fields=['sequence', 'number'], name='uniq_pos_invoice_number')]

    def clean(self):
        super().clean()
        if self.order_id and self.sequence_id and self.order.organisation_id != self.sequence.organisation_id:
            raise ValidationError({'sequence': 'Sequence belongs to another organisation.'})


class ReceiptDispatch(models.Model):
    class State(models.TextChoices):
        AUTHORIZED = "authorized", "Authorized"
        DISPATCHED = "dispatched", "Sent to browser or printer"
        UNCERTAIN = "uncertain", "Delivery uncertain"

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    invoice = models.ForeignKey(InvoiceMaster, on_delete=models.PROTECT, related_name="dispatches")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    channel = models.CharField(max_length=12, choices=(("browser", "Browser"), ("bluetooth", "Bluetooth")))
    state = models.CharField(max_length=12, choices=State.choices, default=State.AUTHORIZED)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class KitchenTicketMaster(models.Model):
    order = models.ForeignKey(OrderMaster, on_delete=models.PROTECT, related_name='kitchen_tickets')
    number = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=[('new','New'),('preparing','Preparing'),('ready','Ready'),('served','Served')], default='new')
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['order','number'], name='unique_order_kot_number')]
        indexes = [models.Index(fields=['status','created_at'], name='kitchen_status_time_idx')]


class KitchenTicketItemMaster(models.Model):
    ticket = models.ForeignKey(KitchenTicketMaster, on_delete=models.PROTECT, related_name='items')
    item = models.ForeignKey(MenuItemMaster, on_delete=models.PROTECT)
    item_name = models.CharField(max_length=180)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    class Meta:
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name='kot_qty_positive'), models.UniqueConstraint(fields=['ticket','item'], name='unique_kot_item')]


class POSAction(models.Model):
    """Append-only application journal. A settlement may precede the order row."""

    class Kind(models.TextChoices):
        CREATED = "created", "Order opened"
        UPDATED = "updated", "Bill updated"
        HELD = "held", "Bill held"
        RESUMED = "resumed", "Hold released"
        RECOVERED = "recovered", "Bill retrieved"
        CANCELLED = "cancelled", "Cancelled"
        KOT = "kot", "Sent to kitchen"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        SERVED = "served", "Served"
        PAYMENT = "payment", "Payment recorded"
        CHECKOUT = "checkout", "Sale completed"
        INVOICE = "invoice", "Invoice issued"
        PRINT = "print", "Print authorised"
        REPRINT = "reprint", "Reprint authorised"
        DISPATCHED = "dispatched", "Receipt sent"
        UNCERTAIN = "uncertain", "Dispatch uncertain"
        KOT_VIEW = "kot_view", "KOT opened"
        SETTLED = "settled", "Provider settlement"
        REFUND = "refund", "Provider refund"
        SNAPSHOT = "snapshot", "Saved bill (historical)"

    occurred_at = models.DateTimeField(default=timezone.now)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    source_key = models.CharField(max_length=80, null=True, unique=True)
    imported = models.BooleanField(default=False)
    organisation = models.ForeignKey(OrganisationMaster, on_delete=models.PROTECT, related_name="+", db_index=False)
    outlet = models.ForeignKey(OutletMaster, on_delete=models.PROTECT, related_name="+", db_index=False)
    order_uuid = models.UUIDField()
    order_number = models.PositiveBigIntegerField(null=True)
    actor_id = models.PositiveBigIntegerField(null=True)
    actor_label = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=16, blank=True)
    mode = models.CharField(max_length=16, blank=True)
    currency = models.CharField(max_length=3)
    coupon = models.CharField(max_length=24, blank=True)
    invoice = models.CharField(max_length=16, blank=True)
    method = models.CharField(max_length=80, blank=True)
    total = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    discount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    gst = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    cess = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    paid = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    details = models.JSONField(default=dict)
    items = models.JSONField(default=list)

    class Meta:
        db_table = "pos_action"
        default_permissions = ()
        indexes = [
            models.Index(fields=["occurred_at", "id"], name="pos_log_time"),
            models.Index(fields=["organisation", "occurred_at", "id"], name="pos_log_org"),
            models.Index(fields=["outlet", "occurred_at", "id"], name="pos_log_outlet"),
            models.Index(fields=["order_uuid", "occurred_at", "id"], name="pos_log_order"),
            models.Index(fields=["kind", "occurred_at", "id"], name="pos_log_kind"),
            models.Index(fields=["actor_id", "occurred_at", "id"], name="pos_log_user"),
            models.Index(fields=["invoice"], name="pos_log_invoice"),
            models.Index(fields=["order_number"], name="pos_log_number"),
        ]
