
# main/printing.py

from base64 import b64encode
from io import BytesIO
from uuid import uuid4

from PIL import Image, ImageOps

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.shortcuts import redirect, render
from django.http import HttpResponseForbidden
from .models import OutletMaster
from .models import (
    MAX_PRINT_LOGO_BYTES, MAX_PRINT_LOGO_PIXELS, read_print_logo,
    OrganisationPrintSettingsMaster,
    OutletPrintSettingsMaster,
)


MAX_STORED_LOGO_BYTES = 2 * 1024 * 1024
RECEIPT_LOGO_SIZE = (256, 176)

PRINT_SETTING_FIELDS = (
    "bill_type",
    "paper_size",
    "template_style",
    "header_message",
    "footer_message",
    "show_address",
    "show_gstin",
    "show_customer",
    "show_tax",
    "print_method",
    "printer_name",
    "auto_print_bill",
    "auto_print_kot",
    "number_of_copies",
    "allow_reprint",
    "duplicate_watermark",
)

BOOLEAN_FIELDS = {
    "show_address",
    "show_gstin",
    "show_customer",
    "show_tax",
    "auto_print_bill",
    "auto_print_kot",
    "allow_reprint",
    "duplicate_watermark",
}

CHOICES = {
    "bill_type": {"thermal", "regular"},
    "paper_size": {"58mm", "80mm", "A4", "A5"},
    "template_style": {"simple", "classic", "professional"},
    "print_method": {"browser", "automatic"},
}

MAX_LENGTHS = {
    "header_message": 80,
    "footer_message": 100,
    "printer_name": 150,
}


def parse_print_settings(post_data):
    """Validate submitted print settings."""

    cleaned = {}

    for field in PRINT_SETTING_FIELDS:

        if field in BOOLEAN_FIELDS:
            cleaned[field] = post_data.get(field) == "on"
            continue

        value = post_data.get(field, "")

        if isinstance(value, str):
            value = value.strip()

        if field in CHOICES and value not in CHOICES[field]:
            raise ValidationError(
                f"Invalid value for {field.replace('_', ' ')}."
            )

        if field in MAX_LENGTHS and len(value) > MAX_LENGTHS[field]:
            raise ValidationError(
                f"{field.replace('_', ' ').title()} is too long."
            )

        if field == "number_of_copies":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ValidationError(
                    "Number of copies must be a valid number."
                )

            if not 1 <= value <= 5:
                raise ValidationError(
                    "Number of copies must be between 1 and 5."
                )

        cleaned[field] = value

    if cleaned["bill_type"] == "thermal":
        if cleaned["paper_size"] not in {"58mm", "80mm"}:
            raise ValidationError(
                "Thermal bills support only 58mm or 80mm paper."
            )

    if cleaned["bill_type"] == "regular":
        if cleaned["paper_size"] not in {"A4", "A5"}:
            raise ValidationError(
                "Regular bills support only A4 or A5 paper."
            )

    return cleaned


def _normalized_logo(stream, bounds):
    with Image.open(stream, formats=("PNG", "JPEG", "WEBP")) as original:
        if original.width * original.height > MAX_PRINT_LOGO_PIXELS:
            raise ValidationError("Logo dimensions are too large.")
        image = ImageOps.exif_transpose(original)
        image.thumbnail(bounds, Image.Resampling.LANCZOS)
        output = BytesIO()
        pixels = image.convert("RGBA")
        clean = Image.new("RGBA", pixels.size)
        clean.paste(pixels)
        clean.save(output, format="PNG")
        return output.getvalue()


def validate_logo_upload(logo):
    # Re-encode to remove metadata and keep the stored image within the same limit.
    with read_print_logo(logo) as image:
        for width, height in ((512, 352), (256, 176), (128, 88), (64, 44)):
            image.thumbnail((width, height), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(output, format="WEBP", quality=90)
            if output.tell() <= MAX_PRINT_LOGO_BYTES:
                return ContentFile(output.getvalue(), name=f"{uuid4().hex}.webp")
    raise ValidationError("Unable to prepare a WebP logo within 200 KB.")


def receipt_logo_source(logo):
    """Embed a bounded PNG so browser and Bluetooth receipts can load it privately."""
    if not logo:
        return ""

    try:
        with logo.storage.open(logo.name, "rb") as stored:
            data = stored.read(MAX_STORED_LOGO_BYTES + 1)
        if len(data) > MAX_STORED_LOGO_BYTES:
            return ""
        image = _normalized_logo(BytesIO(data), RECEIPT_LOGO_SIZE)
    except (OSError, ValueError, ValidationError, Image.DecompressionBombError):
        return ""
    return "data:image/png;base64," + b64encode(image).decode("ascii")


def _delete_old_file_after_commit(field_file, old_name):
    """Delete a replaced file only after the database transaction commits."""

    if old_name:
        storage = field_file.storage
        transaction.on_commit(lambda: storage.delete(old_name))


def resolve_print_values(base, override):
    """Resolve receipt and POS preferences identically, including explicit False."""
    values = {key: getattr(base, key) for key in PRINT_SETTING_FIELDS}
    values.update(logo=base.logo, logo_source="organisation", outlet_settings=override)
    if override:
        values.update({key: getattr(override, key) for key in PRINT_SETTING_FIELDS
                       if getattr(override, key) is not None})
        if override.logo:
            values.update(logo=override.logo, logo_source="outlet")
        elif override.remove_organisation_logo:
            values.update(logo="", logo_source="hidden")
        # An outlet may override only the paper before the parent changes format.
        if override.paper_size and not override.bill_type:
            values["bill_type"] = "thermal" if override.paper_size in ("58mm", "80mm") else "regular"
    sizes = ("80mm", "58mm") if values["bill_type"] == "thermal" else ("A4", "A5")
    if values["paper_size"] not in sizes:
        values["paper_size"] = sizes[0]
    values["number_of_copies"] = max(1, min(5, values["number_of_copies"]))
    return values


def get_effective_print_settings(organisation, outlet=None, *, organisation_settings=None):
    """
    Organisation values are defaults.
    Non-NULL outlet values override those defaults.
    """

    if organisation_settings is None:
        organisation_settings = OrganisationPrintSettingsMaster.objects.filter(
            organisation=organisation,
        ).first() or OrganisationPrintSettingsMaster(organisation=organisation)

    override = None
    if outlet:
        if outlet.organisation_id != organisation.pk:
            raise ValueError("The selected outlet does not belong to this organisation.")
        override = OutletPrintSettingsMaster.objects.filter(outlet=outlet).first()
    return resolve_print_values(organisation_settings, override)


def _save_organisation_settings(
    organisation_settings,
    cleaned,
    uploaded_logo,
    remove_logo,
):
    old_logo_name = (
        organisation_settings.logo.name
        if organisation_settings.logo
        else None
    )

    for field, value in cleaned.items():
        setattr(organisation_settings, field, value)

    if uploaded_logo:
        organisation_settings.logo = uploaded_logo

    elif remove_logo:
        organisation_settings.logo = ""

    organisation_settings.full_clean()
    organisation_settings.save()

    new_logo_name = (
        organisation_settings.logo.name
        if organisation_settings.logo
        else None
    )

    if old_logo_name and old_logo_name != new_logo_name:
        _delete_old_file_after_commit(
            organisation_settings.logo,
            old_logo_name,
        )


def _save_outlet_settings(
    outlet,
    organisation_settings,
    cleaned,
    uploaded_logo,
    remove_logo,
):
    """
    Save only values that differ from organisation defaults.

    Values equal to the organisation default are stored as NULL,
    so the outlet continues inheriting that setting.
    """

    outlet_settings, _ = (
        OutletPrintSettingsMaster.objects.select_for_update()
        .get_or_create(outlet=outlet)
    )

    old_logo_name = (
        outlet_settings.logo.name
        if outlet_settings.logo
        else None
    )

    for field, value in cleaned.items():
        organisation_value = getattr(
            organisation_settings,
            field,
        )

        if value == organisation_value:
            setattr(outlet_settings, field, None)
        else:
            setattr(outlet_settings, field, value)

    if uploaded_logo:
        outlet_settings.logo = uploaded_logo
        outlet_settings.remove_organisation_logo = False

    elif remove_logo:
        # Hide the organisation logo for this outlet.
        outlet_settings.logo = ""
        outlet_settings.remove_organisation_logo = True

    outlet_settings.full_clean()
    outlet_settings.save()

    new_logo_name = (
        outlet_settings.logo.name
        if outlet_settings.logo
        else None
    )

    if old_logo_name and old_logo_name != new_logo_name:
        _delete_old_file_after_commit(
            outlet_settings.logo,
            old_logo_name,
        )


def _reset_outlet_settings(outlet):
    """Remove all outlet overrides and restore organisation inheritance."""

    outlet_settings = (
        OutletPrintSettingsMaster.objects.select_for_update()
        .filter(outlet=outlet)
        .first()
    )

    if not outlet_settings:
        return

    old_logo_name = (
        outlet_settings.logo.name
        if outlet_settings.logo
        else None
    )

    for field in PRINT_SETTING_FIELDS:
        setattr(outlet_settings, field, None)

    outlet_settings.logo = ""
    outlet_settings.remove_organisation_logo = False

    outlet_settings.save()

    if old_logo_name:
        _delete_old_file_after_commit(
            outlet_settings.logo,
            old_logo_name,
        )


def get_print_preview_business_details(organisation, outlet):
    """Get business details from the organisation and selected outlet."""

    address = organisation.address or ""
    phone = organisation.phone_number or ""
    gstin = ""

    if outlet:
        address = outlet.address or address
        phone = outlet.phone_number or phone

        registration = outlet.default_gst_registration

        if (
            registration
            and registration.organisation_id == organisation.pk
            and registration.status == "active"
        ):
            gstin = registration.gstin or ""

    return {
        "preview_business_name": organisation.name,
        "preview_outlet_name": outlet.name if outlet else "",
        "preview_address": address,
        "preview_phone": phone,
        "preview_gstin": gstin,
    }


def sample_receipt(business_details):
    """Use the same sample for the live preview and the connected printer test."""
    return {
        "seller": {
            "organisation": business_details["preview_business_name"] or "Your Business",
            "address": business_details["preview_address"],
            "phone": business_details["preview_phone"],
            "gstin": business_details["preview_gstin"],
        },
        "currency": "INR",
        "lines": [
            {"item_name": "Product One", "quantity": 2, "subtotal": 598},
            {"item_name": "Product Two", "quantity": 1, "subtotal": 129},
        ],
        "subtotal": 727, "gst_amount": "36.35", "total": "763.35",
        "packaging": 0, "discount": 0, "cess_amount": 0,
    }


@transaction.atomic
def print_settings_page(request):

    organisation = request.workspace_organisation
    outlet = request.workspace_outlet
    membership = request.workspace_membership

    if not outlet:
        messages.error(
            request,
            "Please select an outlet before opening print settings.",
        )
        return redirect("main:dashboard")

    if outlet.organisation_id != organisation.pk:
        return redirect("main:dashboard")


    is_owner = membership.role.code == "owner"

    if is_owner:
        selected_scope = request.GET.get(
            "scope",
            request.POST.get("setting_scope", "organisation"),
        )

        if selected_scope == "organisation":
            setting_scope = "organisation"
            selected_outlet = outlet

        elif selected_scope == "outlet":
            setting_scope = "outlet"
            selected_outlet = outlet

        elif selected_scope.startswith("outlet_"):
            try:
                outlet_id = int(selected_scope.replace("outlet_", "", 1))
            except ValueError:
                return HttpResponseForbidden("Invalid outlet selection.")

            selected_outlet = OutletMaster.objects.filter(
                pk=outlet_id,
                organisation=organisation,
                is_active=True,
            ).first()

            if not selected_outlet:
                return HttpResponseForbidden("Invalid outlet selection.")

            setting_scope = "outlet"

        else:
            return HttpResponseForbidden("Invalid settings scope.")

    else:
        setting_scope = "outlet"
        selected_outlet = outlet

    settings_rows = OrganisationPrintSettingsMaster.objects.filter(organisation=organisation)
    organisation_settings = (
        settings_rows.select_for_update().first() if request.method == "POST" else settings_rows.first()
    ) or OrganisationPrintSettingsMaster(organisation=organisation)

    if request.method == "POST":

        try:
            action = request.POST.get("action", "save")

            if action == "reset_outlet":
                if setting_scope != "outlet":
                    raise ValidationError(
                        "Outlet settings cannot be reset in this scope."
                    )

                _reset_outlet_settings(selected_outlet)

                messages.success(
                    request,
                    "This outlet now uses organisation print defaults.",
                )

                return redirect(
                    f"{request.path}?scope=outlet_{selected_outlet.pk}"
                    if is_owner
                    else request.path
                )

            cleaned = parse_print_settings(request.POST)
            if not request.workspace_license.kitchen:
                cleaned.pop("auto_print_kot", None)

            uploaded_logo = request.FILES.get("logo")
            remove_logo = request.POST.get("remove_logo") == "true"

            if uploaded_logo:
                uploaded_logo = validate_logo_upload(uploaded_logo)

            if setting_scope == "organisation":

                if not is_owner:
                    raise ValidationError(
                        "Only the organisation owner can change "
                        "organisation print defaults."
                    )

                if organisation_settings.pk is None:
                    organisation_settings, _ = settings_rows.select_for_update().get_or_create(
                        organisation=organisation,
                    )
                _save_organisation_settings(
                    organisation_settings,
                    cleaned,
                    uploaded_logo,
                    remove_logo,
                )

                messages.success(
                    request,
                    "Organisation print defaults saved successfully.",
                )

            else:
                _save_outlet_settings(
                    selected_outlet,
                    organisation_settings,
                    cleaned,
                    uploaded_logo,
                    remove_logo,
                )

                messages.success(
                    request,
                    f"Print settings saved for {selected_outlet.name}.",
                )

            return redirect(
                f"{request.path}?scope=outlet_{selected_outlet.pk}"
                if is_owner and setting_scope == "outlet"
                else f"{request.path}?scope=organisation"
                if is_owner
                else request.path
            )

        except ValidationError as exc:
            error_message = (
                " ".join(exc.messages)
                if hasattr(exc, "messages")
                else str(exc)
            )
            messages.error(request, error_message)

    # Organisation scope shows only organisation defaults.
    # Outlet scope shows the effective settings for the selected outlet.
    print_values = get_effective_print_settings(
        organisation,
        selected_outlet if setting_scope == "outlet" else None,
        organisation_settings=organisation_settings,
    )

    business_details = get_print_preview_business_details(
        organisation,
        selected_outlet,
    )

    context = {
        "page_name": "print-settings",
        "membership": membership,
        "organisation": organisation,
        "selected_outlet": outlet,
        "organisation_print_settings": organisation_settings,
        "print_settings": organisation_settings,
        "print_values": print_values,
        "logo_preview_src": receipt_logo_source(print_values["logo"]),
        "setting_scope": setting_scope,
        "is_owner": is_owner,
        "workspace_outlets": request.workspace_outlets,
        "print_selected_outlet": selected_outlet,
        "outlet_has_overrides": bool(
            print_values["outlet_settings"]
        ),
        "sample_methods": ("Cash",),
        "sample_bill": sample_receipt(business_details),
    }

    return render(
        request,
        "main/print-settings.html",
        context,
    )
