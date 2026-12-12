from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404, redirect, render

from .models import OrganisationPaymentTypeMaster
from .audit import record_audit
from .payment_confirmation import merchant_for_method


# =========================================================
# DEFAULT PAYMENT TYPES
# =========================================================

DEFAULT_PAYMENT_TYPES = [
    {
        "name": "Cash",
        "category": OrganisationPaymentTypeMaster.CATEGORY_CASH,
        "is_active": True,
        "display_order": 1,
    },
    {
        "name": "UPI",
        "category": OrganisationPaymentTypeMaster.CATEGORY_UPI,
        "is_active": True,
        "display_order": 2,
    },
    {
        "name": "Card",
        "category": OrganisationPaymentTypeMaster.CATEGORY_CARD,
        "is_active": True,
        "display_order": 3,
    },
    {
        "name": "Bank Transfer",
        "category": OrganisationPaymentTypeMaster.CATEGORY_BANK,
        "is_active": True,
        "display_order": 4,
    },
    {
        "name": "Cheque",
        "category": OrganisationPaymentTypeMaster.CATEGORY_CHEQUE,
        "is_active": False,
        "display_order": 5,
    },
    {
        "name": "Wallet",
        "category": OrganisationPaymentTypeMaster.CATEGORY_WALLET,
        "is_active": False,
        "display_order": 6,
    },
    {
        "name": "Gift Voucher",
        "category": OrganisationPaymentTypeMaster.CATEGORY_VOUCHER,
        "is_active": False,
        "display_order": 7,
    },
]


# =========================================================
# CREATE DEFAULT PAYMENT TYPES
# =========================================================

def create_default_payment_types(organisation, *, new_organisation=False):
    """
    Create default payment types for a newly registered organisation.

    Safe to call more than once:
    existing payment types will not be duplicated or overwritten on the normal
    path. The bulk path is for an organisation being created in this transaction.
    """

    if not organisation or not organisation.pk:
        raise ValueError("A saved organisation is required.")

    payment_types = OrganisationPaymentTypeMaster.objects.filter(organisation=organisation)
    if new_organisation:
        payment_types.bulk_create([
            OrganisationPaymentTypeMaster(organisation=organisation, is_system=True, **defaults)
            for defaults in DEFAULT_PAYMENT_TYPES
        ])
    else:
        with transaction.atomic():
            for entry in DEFAULT_PAYMENT_TYPES:
                payment_types.get_or_create(
                    organisation=organisation,
                    name=entry["name"],
                    defaults={**entry, "is_system": True},
                )

    return payment_types.order_by("display_order", "name")


# =========================================================
# PAYMENT TYPES PAGE
# =========================================================

def payment_types_page(request):
    organisation = request.workspace_organisation

    payment_type_queryset = OrganisationPaymentTypeMaster.objects.filter(
        organisation=organisation
    )

    # -----------------------------------------------------
    # CREATE / UPDATE PAYMENT TYPE
    # -----------------------------------------------------

    if request.method == "POST":

        action = request.POST.get("action", "").strip()

        name = request.POST.get("name", "").strip()
        category = request.POST.get("category", "").strip()
        is_active = "is_active" in request.POST

        valid_categories = dict(
            OrganisationPaymentTypeMaster.CATEGORY_CHOICES
        )

        # Validate action
        if action not in ("create_payment_type", "update_payment_type"):
            messages.error(request, "Invalid payment method action.")
            return redirect("main:payment-types")

        # Validate name
        if not name:
            messages.error(request, "Please enter a payment method name.")
            return redirect("main:payment-types")

        if len(name) > 80:
            messages.error(
                request,
                "Payment method name cannot exceed 80 characters."
            )
            return redirect("main:payment-types")

        # Validate category
        if category not in valid_categories:
            messages.error(
                request,
                "Please select a valid payment method category."
            )
            return redirect("main:payment-types")

        upi_id = ""
        if category == OrganisationPaymentTypeMaster.CATEGORY_UPI:
            upi_id = request.POST.get("upi_id", "").strip()
            field = OrganisationPaymentTypeMaster._meta.get_field("upi_id")
            try:
                if not upi_id:
                    raise ValidationError("Enter the UPI ID that should receive payments.")
                field.clean(upi_id, None)
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
                return redirect("main:payment-types")

        # -------------------------------------------------
        # CREATE PAYMENT TYPE
        # -------------------------------------------------

        if action == "create_payment_type":

            # Prevent duplicate names within this organisation.
            if payment_type_queryset.filter(name__iexact=name).exists():
                messages.error(
                    request,
                    "A payment method with this name already exists."
                )
                return redirect("main:payment-types")

            try:
                with transaction.atomic():

                    last_order = payment_type_queryset.aggregate(
                        max_order=Max("display_order")
                    )["max_order"] or 0

                    payment_type = OrganisationPaymentTypeMaster.objects.create(
                        organisation=organisation,
                        name=name,
                        category=category,
                        upi_id=upi_id,
                        is_active=is_active,
                        display_order=last_order + 1,
                        is_system=False,
                    )
                    record_audit("payment_method.created", organisation.pk, request.user.pk, payment_type.pk)

                messages.success(
                    request,
                    f"{name} payment method added successfully."
                )

            except IntegrityError:
                messages.error(
                    request,
                    "This payment method already exists. Please try another name."
                )

            return redirect("main:payment-types")

        # -------------------------------------------------
        # UPDATE PAYMENT TYPE
        # -------------------------------------------------

        if action == "update_payment_type":

            payment_id = request.POST.get("payment_id", "").strip()

            if not payment_id.isdecimal():
                messages.error(request, "Invalid payment method.")
                return redirect("main:payment-types")

            # Important: retrieve only a payment method belonging
            # to the currently active organisation.
            payment_type = get_object_or_404(
                payment_type_queryset,
                pk=int(payment_id),
            )

            # Prevent duplicate names, excluding the current record.
            duplicate_exists = payment_type_queryset.filter(
                name__iexact=name
            ).exclude(pk=payment_type.pk).exists()

            if duplicate_exists:
                messages.error(
                    request,
                    "Another payment method already uses this name."
                )
                return redirect("main:payment-types")

            try:
                with transaction.atomic():
                    payment_type = payment_type_queryset.select_for_update().get(pk=payment_type.pk)
                    if merchant_for_method(payment_type) and (
                        category != payment_type.category or upi_id != payment_type.upi_id
                    ):
                        messages.error(request, "Change the provider configuration before changing this category or UPI ID.")
                        return redirect("main:payment-types")

                    payment_type.name = name
                    payment_type.category = category
                    payment_type.upi_id = upi_id
                    payment_type.is_active = is_active

                    payment_type.save(
                        update_fields=[
                            "name",
                            "category",
                            "upi_id",
                            "is_active",
                            "updated_at",
                        ]
                    )
                    record_audit("payment_method.updated", organisation.pk, request.user.pk, payment_type.pk)

                messages.success(
                    request,
                    f"{name} payment method updated successfully."
                )

            except IntegrityError:
                messages.error(
                    request,
                    "Unable to update this payment method. Please try another name."
                )

            return redirect("main:payment-types")

    # -----------------------------------------------------
    # DISPLAY PAYMENT TYPES
    # -----------------------------------------------------

    payment_types = payment_type_queryset.order_by(
        "display_order",
        "name",
    )
    for payment_type in payment_types:
        if payment_type.category == "upi":
            payment_type.pos_provider_connected = merchant_for_method(payment_type) is not None

    return render(
        request,
        "main/payment-types.html",
        {
            "page_name": "payment-types",
            "membership": request.workspace_membership,
            "organisation": organisation,
            "payment_types": payment_types,
        },
    )
