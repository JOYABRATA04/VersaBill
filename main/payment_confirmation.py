"""Accept authenticated settlement records from a trusted payment adapter."""

import hashlib
import hmac
import json
import re
import time
from decimal import Decimal
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import pos_activity as activity
from .audit import record_audit
from .models import OrganisationPaymentTypeMaster, OutletMaster, PaymentConfirmation, PaymentRefund


def merchant_for_method(method):
    for merchant, config in settings.PAYMENT_MERCHANTS.items():
        if config["organisation"] == method.organisation_id and method.pk in config["payment_types"]:
            return merchant
    return None


def checkout_payment_types(organisation):
    methods = OrganisationPaymentTypeMaster.objects.filter(organisation=organisation, is_active=True)
    visible = []
    for method in methods:
        merchant = merchant_for_method(method)
        method.manual_upi = method.category == "upi" and bool(method.upi_id) and merchant is None
        method.checkout_available = method.category == "cash" or merchant is not None or method.manual_upi
        if method.checkout_available or method.category == "upi":
            visible.append(method)
    return visible


@csrf_exempt
@require_POST
@never_cache
def settlement_webhook(request, merchant):
    config = settings.PAYMENT_MERCHANTS.get(merchant)
    stamp = request.headers.get("X-VersaBill-Timestamp", "")
    signature = request.headers.get("X-VersaBill-Signature", "")
    if (
        not config or not re.fullmatch(r"[0-9]{1,12}", stamp)
        or abs(time.time() - int(stamp)) > 300
        or not re.fullmatch(r"[a-f0-9]{64}", signature)
    ):
        return JsonResponse({"error": "Invalid authentication."}, status=401)

    body = request.body
    if len(body) > 8192:
        return JsonResponse({"error": "Event too large."}, status=413)
    signed = merchant.encode() + b"." + stamp.encode() + b"." + body
    expected = hmac.new(config["secret"].encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return JsonResponse({"error": "Invalid authentication."}, status=401)

    try:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("status") not in {"settled", "refunded"}:
            raise ValueError
        reference = data["reference"]
        amount = data["amount"]
        currency = data["currency"]
        order_id = UUID(data["order_id"])
        outlet_id, method_id = data["outlet_id"], data["payment_type_id"]
        if (
            not re.fullmatch(r"[A-Za-z0-9._:-]{1,150}", reference)
            or not re.fullmatch(r"[0-9]{1,13}\.[0-9]{2}", amount)
            or Decimal(amount) <= 0 or not re.fullmatch(r"[A-Z]{3}", currency)
            or type(outlet_id) is not int or not 0 < outlet_id < 2**63
            or type(method_id) is not int or method_id not in config["payment_types"]
        ):
            raise ValueError
        if data["status"] == "refunded" and not re.fullmatch(
            r"[A-Za-z0-9._:-]{1,150}", data["original_reference"],
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        return JsonResponse({"error": "Invalid settlement event."}, status=400)

    organisation_id = config["organisation"]
    outlet_exists = OutletMaster.objects.filter(pk=outlet_id, organisation_id=organisation_id).exists()
    method_exists = OrganisationPaymentTypeMaster.objects.filter(
        pk=method_id, organisation_id=organisation_id,
    ).exclude(category="cash").exists()
    if not outlet_exists or not method_exists:
        return JsonResponse({"error": "Invalid settlement scope."}, status=400)

    values = {
        "organisation_id": organisation_id, "outlet_id": outlet_id, "payment_type_id": method_id,
        "order_id": order_id, "amount": Decimal(amount), "currency": currency,
    }
    if data["status"] == "refunded":
        return record_refund(merchant, reference.upper(), data["original_reference"].upper(), values)
    return record_settlement(merchant, reference.upper(), values)


@transaction.atomic
def record_settlement(merchant, reference, values):
    confirmation, created = PaymentConfirmation.objects.get_or_create(
        merchant=merchant, reference=reference.upper(), defaults=values,
    )
    if any(getattr(confirmation, field) != value for field, value in values.items()):
        return JsonResponse({"error": "Conflicting settlement."}, status=409)
    if created:
        activity.provider_event(confirmation).save(force_insert=True)
        record_audit("payment.provider_confirmed", confirmation.organisation_id, None, confirmation.pk)
    return JsonResponse({"ok": True}, status=201 if created else 200)


@transaction.atomic
def record_refund(merchant, reference, original_reference, values):
    amount = values["amount"]
    scope = {field: value for field, value in values.items() if field != "amount"}
    # Checkout takes the outlet before the settlement. Keep that ordering
    # when recording a refund and its outlet-linked journal entry.
    if not OutletMaster.objects.select_for_update().filter(
        pk=values["outlet_id"], organisation_id=values["organisation_id"],
    ).exists():
        return JsonResponse({"error": "Invalid settlement scope."}, status=400)
    confirmation = PaymentConfirmation.objects.select_for_update().filter(
        merchant=merchant, reference=original_reference, **scope,
    ).first()
    if not confirmation:
        return JsonResponse({"error": "Original settlement is unavailable. Retry after settlement."}, status=409)

    prior = PaymentRefund.objects.filter(merchant=merchant, reference=reference).first()
    if prior:
        if prior.confirmation_id != confirmation.pk or prior.amount != amount:
            return JsonResponse({"error": "Conflicting refund."}, status=409)
        return JsonResponse({"ok": True})

    refunded = confirmation.refunds.aggregate(total=Sum("amount", default=Decimal("0.00")))["total"]
    if refunded + amount > confirmation.amount:
        return JsonResponse({"error": "Refund exceeds the verified settlement."}, status=409)
    refund, created = PaymentRefund.objects.get_or_create(
        merchant=merchant, reference=reference, defaults={"confirmation": confirmation, "amount": amount},
    )
    if not created and (refund.confirmation_id != confirmation.pk or refund.amount != amount):
        return JsonResponse({"error": "Conflicting refund."}, status=409)
    if created:
        activity.provider_event(confirmation, refund).save(force_insert=True)
        record_audit("payment.provider_refunded", confirmation.organisation_id, None, refund.pk)
    return JsonResponse({"ok": True}, status=201 if created else 200)
