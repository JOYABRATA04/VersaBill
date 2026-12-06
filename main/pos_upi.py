"""Generate a UPI QR for a payment row without recording a payment."""

import re
from decimal import Decimal
from urllib.parse import quote, urlencode
from uuid import UUID

import qrcode
from qrcode.image.svg import SvgPathFillImage

from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access_control import workspace_required
from .models import OrganisationPaymentTypeMaster
from .services.pricing import currency_for


@workspace_required(permission="pos.use", require_outlet=True)
@require_GET
@never_cache
def upi_qr(request):
    method_id = request.GET.get("method", "")
    amount_text = request.GET.get("amount", "")
    try:
        order_id = UUID(request.GET.get("order_id", ""))
    except ValueError:
        return HttpResponseBadRequest("Invalid checkout reference.")
    if request.GET.get("outlet_id") != str(request.workspace_outlet.pk):
        return HttpResponseBadRequest("Outlet changed. Reload POS.")
    if not re.fullmatch(r"[0-9]{1,19}", method_id):
        return HttpResponseBadRequest("Invalid payment method.")
    if not re.fullmatch(r"[0-9]{1,13}\.[0-9]{2}", amount_text):
        return HttpResponseBadRequest("Invalid payment amount.")
    if Decimal(amount_text) <= 0:
        return HttpResponseBadRequest("Payment amount must be positive.")

    organisation = request.workspace_organisation
    method = get_object_or_404(
        OrganisationPaymentTypeMaster,
        pk=int(method_id),
        organisation=organisation,
        is_active=True,
        category=OrganisationPaymentTypeMaster.CATEGORY_UPI,
    )
    if currency_for(request.workspace_outlet) != "INR":
        return HttpResponseBadRequest("UPI QR is available for INR bills only.")
    if not method.upi_id:
        return HttpResponseBadRequest("This payment method needs a UPI ID.")
    try:
        method.upi_id_validator(method.upi_id)
    except ValidationError:
        return HttpResponseBadRequest("This payment method has an invalid UPI ID.")

    # The amount comes from the POS payment row for display only. Checkout
    # independently verifies pricing and payment totals before saving a sale.
    uri = "upi://pay?" + urlencode(
        {
            "pa": method.upi_id,
            "pn": organisation.name,
            "tr": order_id.hex,
            "am": amount_text,
            "cu": "INR",
        },
        quote_via=quote,
    )
    qr = qrcode.make(uri, image_factory=SvgPathFillImage)
    return HttpResponse(qr.to_string(), content_type="image/svg+xml")
