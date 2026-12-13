
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils.dateparse import parse_date

from .models import (
    GSTRegistrationMaster,
    OutletGSTRegistrationMaster,
    OrganisationGSTSettingsMaster,
    OutletMaster,
)


# =========================================================
# COMMON HELPERS
# =========================================================

def _raise_error(message):
    raise ValidationError(message)


def _get_registration(organisation, registration_id):
    if not registration_id:
        _raise_error("Please select a GST registration.")

    registration = GSTRegistrationMaster.objects.filter(
        pk=registration_id,
        organisation=organisation,
    ).first()

    if not registration:
        _raise_error("GST registration not found.")

    return registration


def _get_outlet(organisation, outlet_id, allowed_outlets=None):
    if not outlet_id:
        _raise_error("Please select an outlet.")

    queryset = OutletMaster.objects.filter(
        organisation=organisation,
        is_active=True,
    )

    # Restrict the operation to outlets accessible to this membership.
    if allowed_outlets is not None:
        queryset = queryset.filter(
            pk__in=allowed_outlets.values("pk")
        )

    outlet = queryset.filter(pk=outlet_id).first()

    if not outlet:
        _raise_error(
            "The selected outlet does not exist or you do not have access to it."
        )

    return outlet


def _get_error_message(error):
    if hasattr(error, "messages"):
        return "; ".join(error.messages)

    return str(error)


def _get_registration_data(data, include_status=False):
    """
    Extract only fields that organisation users are allowed to manage.
    """

    fields = {
        "gstin": data.get("gstin", "").strip().upper(),
        "legal_name": data.get("legal_name", "").strip(),
        "trade_name": data.get("trade_name", "").strip(),
        "registration_type": data.get(
            "registration_type",
            GSTRegistrationMaster.TYPE_REGULAR,
        ),
        "registration_date": None,
        "state_name": data.get("state_name", "").strip(),
        "registered_address": data.get(
            "registered_address",
            "",
        ).strip(),
        "pincode": data.get("pincode", "").strip(),
        "email": data.get("email", "").strip(),
        "contact_number": data.get("contact_number", "").strip(),
    }

    date_value = data.get("registration_date", "").strip()

    if date_value:
        fields["registration_date"] = parse_date(date_value)

        if not fields["registration_date"]:
            _raise_error("Please enter a valid registration date.")

    if include_status:
        fields["status"] = data.get(
            "status",
            GSTRegistrationMaster.STATUS_ACTIVE,
        )

    return fields


# =========================================================
# 1. GST REGISTRATION MANAGEMENT
# =========================================================

@transaction.atomic
def create_gst_registration(organisation, data):
    """
    Create a GST registration for the current organisation.
    """

    registration = GSTRegistrationMaster(
        organisation=organisation,
        **_get_registration_data(data),
    )

    registration.full_clean()
    registration.save()

    return registration


@transaction.atomic
def update_gst_registration(
    organisation,
    registration_id,
    data,
):
    """
    Update a GST registration belonging to the organisation.
    """

    registration = _get_registration(
        organisation,
        registration_id,
    )

    registration_data = _get_registration_data(
        data,
        include_status=True,
    )

    for field, value in registration_data.items():
        setattr(registration, field, value)

    registration.full_clean()
    registration.save()

    # A suspended or cancelled registration must not remain
    # assigned as an active GST registration to any outlet.
    if registration.status != GSTRegistrationMaster.STATUS_ACTIVE:

        assignments = OutletGSTRegistrationMaster.objects.filter(
            organisation=organisation,
            gst_registration=registration,
        )

        outlet_ids = assignments.values_list(
            "outlet_id",
            flat=True,
        )

        OutletMaster.objects.filter(
            organisation=organisation,
            pk__in=outlet_ids,
            default_gst_registration=registration,
        ).update(
            default_gst_registration=None
        )

        assignments.update(is_active=False)

    return registration


# =========================================================
# 2. OUTLET GST REGISTRATION ASSIGNMENT
# =========================================================

@transaction.atomic
def assign_gst_registration(
    organisation,
    outlet_id,
    registration_id,
    allowed_outlets=None,
):
    """
    Assign an organisation GST registration to an accessible outlet.

    Existing inactive assignments are reactivated.
    """

    outlet = _get_outlet(
        organisation,
        outlet_id,
        allowed_outlets,
    )

    registration = _get_registration(
        organisation,
        registration_id,
    )

    if registration.status != GSTRegistrationMaster.STATUS_ACTIVE:
        _raise_error(
            "Only active GST registrations can be assigned to an outlet."
        )

    assignment, created = (
        OutletGSTRegistrationMaster.objects.get_or_create(
            organisation=organisation,
            outlet=outlet,
            gst_registration=registration,
            defaults={
                "is_active": True,
            },
        )
    )

    if not created and not assignment.is_active:
        assignment.is_active = True
        assignment.full_clean()
        assignment.save(update_fields=["is_active"])

    return assignment


@transaction.atomic
def set_default_gst_registration(
    organisation,
    outlet_id,
    registration_id,
    allowed_outlets=None,
):
    """
    Set the default GST registration for an outlet.

    The registration must already be actively assigned.
    """

    outlet = _get_outlet(
        organisation,
        outlet_id,
        allowed_outlets,
    )

    registration = _get_registration(
        organisation,
        registration_id,
    )

    if registration.status != GSTRegistrationMaster.STATUS_ACTIVE:
        _raise_error(
            "A suspended or cancelled registration cannot be selected as default."
        )

    assignment = OutletGSTRegistrationMaster.objects.filter(
        organisation=organisation,
        outlet=outlet,
        gst_registration=registration,
        is_active=True,
    ).first()

    if not assignment:
        _raise_error(
            "Assign this GST registration to the outlet before setting it as default."
        )

    outlet.default_gst_registration = registration
    outlet.save(
        update_fields=["default_gst_registration"]
    )

    return outlet


@transaction.atomic
def deactivate_gst_assignment(
    organisation,
    outlet_id,
    registration_id,
    allowed_outlets=None,
):
    """
    Deactivate a GST registration assignment.

    If it is the outlet's default registration, clear the default.
    """

    outlet = _get_outlet(
        organisation,
        outlet_id,
        allowed_outlets,
    )

    registration = _get_registration(
        organisation,
        registration_id,
    )

    assignment = OutletGSTRegistrationMaster.objects.filter(
        organisation=organisation,
        outlet=outlet,
        gst_registration=registration,
    ).first()

    if not assignment:
        _raise_error(
            "This GST registration is not assigned to the selected outlet."
        )

    assignment.is_active = False
    assignment.save(
        update_fields=["is_active"]
    )

    if outlet.default_gst_registration_id == registration.pk:
        outlet.default_gst_registration = None
        outlet.save(
            update_fields=["default_gst_registration"]
        )

    return assignment


# =========================================================
# 3. ORGANISATION GST BILLING PREFERENCES
# =========================================================

@transaction.atomic
def save_gst_billing_preferences(organisation, data):
    """
    Create or update organisation-level GST billing preferences.
    """

    settings = OrganisationGSTSettingsMaster.objects.filter(
        organisation=organisation,
    ).first() or OrganisationGSTSettingsMaster(organisation=organisation)

    settings.enable_gst_billing = (
        data.get("enable_gst_billing", False)
    )

    settings.enable_non_gst_billing = (
        data.get("enable_non_gst_billing", False)
    )

    settings.default_billing_mode = data.get(
        "default_billing_mode",
        "",
    )

    settings.price_mode = data.get(
        "price_mode",
        "",
    )

    settings.full_clean()
    settings.save()

    return settings


# =========================================================
# 4. GST PAGE DATA
# =========================================================

def get_gst_settings_data(
    organisation,
    allowed_outlets=None,
):
    """
    Prepare GST settings data for the current organisation.

    Registrations and billing preferences are organisation-wide.
    Outlet assignments are limited to accessible outlets.
    """

    registrations = GSTRegistrationMaster.objects.filter(
        organisation=organisation,
    ).order_by("legal_name")

    outlets = OutletMaster.objects.filter(
        organisation=organisation,
        is_active=True,
    )

    if allowed_outlets is not None:
        outlets = outlets.filter(
            pk__in=allowed_outlets.values("pk")
        )

    outlets = outlets.select_related("default_gst_registration").order_by("name")

    assignments = (
        OutletGSTRegistrationMaster.objects.filter(
            organisation=organisation,
            outlet__in=outlets,
        )
        .select_related(
            "outlet",
            "gst_registration",
        )
        .order_by(
            "outlet__name",
            "gst_registration__legal_name",
        )
    )

    billing_settings = OrganisationGSTSettingsMaster.objects.filter(
        organisation=organisation,
    ).first() or OrganisationGSTSettingsMaster(
        organisation=organisation,
        enable_gst_billing=False,
        default_billing_mode=OrganisationGSTSettingsMaster.MODE_NON_GST,
    )

    return {
        "gst_registrations": registrations,
        "gst_assignments": assignments,
        "gst_outlets": outlets,
        "gst_billing_settings": billing_settings,
    }


# =========================================================
# 5. GST PAGE REQUEST HANDLER
# =========================================================

def gst_settings_page(request):
    """
    Main GST settings page.

    This function handles:
    - GET: Display GST settings.
    - POST: Process GST registration and settings operations.

    The calling view must use workspace_required with
    settings.manage and require_outlet=False.
    """

    organisation = request.workspace_organisation
    allowed_outlets = request.workspace_outlets

    if request.method == "POST":

        action = request.POST.get("action", "").strip()

        try:

            # ---------------------------------------------
            # CREATE GST REGISTRATION
            # ---------------------------------------------

            if action == "create_registration":

                create_gst_registration(
                    organisation,
                    request.POST,
                )

                messages.success(
                    request,
                    "GST registration created successfully.",
                )

            # ---------------------------------------------
            # UPDATE GST REGISTRATION
            # ---------------------------------------------

            elif action == "update_registration":

                update_gst_registration(
                    organisation,
                    request.POST.get("registration_id"),
                    request.POST,
                )

                messages.success(
                    request,
                    "GST registration updated successfully.",
                )

            # ---------------------------------------------
            # ASSIGN GST REGISTRATION TO OUTLET
            # ---------------------------------------------

            elif action == "assign_registration":

                assign_gst_registration(
                    organisation,
                    request.POST.get("outlet_id"),
                    request.POST.get("registration_id"),
                    allowed_outlets,
                )

                messages.success(
                    request,
                    "GST registration assigned to the outlet successfully.",
                )

            # ---------------------------------------------
            # SET DEFAULT GST REGISTRATION
            # ---------------------------------------------

            elif action == "set_default_registration":

                set_default_gst_registration(
                    organisation,
                    request.POST.get("outlet_id"),
                    request.POST.get("registration_id"),
                    allowed_outlets,
                )

                messages.success(
                    request,
                    "Default GST registration updated successfully.",
                )

            # ---------------------------------------------
            # DEACTIVATE OUTLET GST ASSIGNMENT
            # ---------------------------------------------

            elif action == "deactivate_assignment":

                deactivate_gst_assignment(
                    organisation,
                    request.POST.get("outlet_id"),
                    request.POST.get("registration_id"),
                    allowed_outlets,
                )

                messages.success(
                    request,
                    "GST registration assignment deactivated successfully.",
                )

            # ---------------------------------------------
            # SAVE BILLING PREFERENCES
            # ---------------------------------------------

            elif action == "save_billing_preferences":

                save_gst_billing_preferences(
                    organisation,
                    {
                        "enable_gst_billing": (
                            request.POST.get("enable_gst_billing") == "on"
                        ),
                        "enable_non_gst_billing": (
                            request.POST.get("enable_non_gst_billing") == "on"
                        ),
                        "default_billing_mode": request.POST.get(
                            "default_billing_mode",
                            "",
                        ),
                        "price_mode": request.POST.get(
                            "price_mode",
                            "",
                        ),
                    },
                )

                messages.success(
                    request,
                    "GST billing preferences saved successfully.",
                )

            else:
                _raise_error("Invalid GST operation.")

        except ValidationError as error:
            messages.error(
                request,
                _get_error_message(error),
            )

        except (ValueError, TypeError):
            messages.error(
                request,
                "Invalid information submitted. Please check your entries.",
            )

        return redirect("main:tax")

    # ---------------------------------------------
    # GET: DISPLAY GST SETTINGS
    # ---------------------------------------------

    context = {
        "page_name": "tax",
        "organisation": organisation,
        "membership": request.workspace_membership,
    }

    context.update(
        get_gst_settings_data(
            organisation,
            allowed_outlets,
        )
    )

    return render(
        request,
        "main/tax.html",
        context,
    )
