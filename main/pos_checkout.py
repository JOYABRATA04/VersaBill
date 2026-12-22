"""Complete a sale using recorded counter payments and verified electronic tenders."""
import hashlib
import json
import re
import uuid
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_GET
from . import pos_activity as activity
from .access_control import PlanLimit, count_sale
from .timing import measure_billing_stage, measure_billing_transaction
from .audit import record_audit
from .models import (OrganisationMaster, OutletMaster, CustomerMaster, OrderMaster,
    OrderItemMaster, OrderPaymentMaster, OrganisationPaymentTypeMaster, CouponCodeMaster,
    CouponMaster, GSTRegistrationMaster, PaymentConfirmation)
from .payment_confirmation import merchant_for_method
from .pos_drafts import (cashier_orders, endpoint, text, version, customer_data,
                         retry_pos_write, retryable_write_body)
from .services.pricing import quote_cart, quote_fingerprint, first_order_eligible, parse_cart, MODES
from .coupon_management import redeem_coupon
from .pos_invoices import issue_invoice, print_settings, receipt_info, validate_scope
from .services.stock import deduct_sale_stock, check_stock
from .services.restaurant import assign_table, validate_sent, send_delta, enabled
from .services.order_numbering import assign_number

ZERO = Decimal('0.00')


def amount(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,13}(?:\.[0-9]{1,2})?', value):
        raise ValidationError('Enter a valid payment amount (maximum two decimal places).')
    return Decimal(value).quantize(Decimal('0.01'))


class PaymentPending(Exception):
    pass


def parse_payments(order, rows, total, currency):
    if not isinstance(rows, list) or len(rows)>10:
        raise ValidationError('Use at most 10 payment entries.')
    if total == ZERO:
        if rows:
            raise ValidationError('A zero-value order needs no payment entries.')
        return []
    if not rows:
        raise ValidationError('Select a payment method.')
    method_ids = set()
    for row in rows:
        value = row.get('method_id') if isinstance(row, dict) else None
        if isinstance(value, str):
            pk = value.strip()
            if re.fullmatch(r'[1-9][0-9]{0,18}', pk):
                method_ids.add(int(pk))
    methods = OrganisationPaymentTypeMaster.objects.filter(
        organisation_id=order.organisation_id, is_active=True,
    ).in_bulk(method_ids)

    result=[]
    seen_confirmations = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValidationError('Invalid payment entry.')
        pk=text(row,'method_id',19)
        if not re.fullmatch(r'[1-9][0-9]{0,18}',pk):
            raise ValidationError('Invalid payment method.')
        method = methods.get(int(pk))
        if not method or method.category!=text(row,'category',20) or method.name!=text(row,'name',80):
            raise ValidationError('Payment method changed or is no longer available. Reload payment settings.')
        paid=amount(row.get('amount'))
        if paid<=ZERO:
            raise ValidationError('Payment amounts must be positive.')
        received=amount(row.get('received')) if method.category=='cash' else paid
        if received<paid:
            raise ValidationError('Cash received is less than the cash payment amount.')
        reference=text(row,'reference',150)
        confirmation = None
        merchant = merchant_for_method(method) if method.category != "cash" else None
        cashier_confirmed_upi = method.category == "upi" and merchant is None
        if cashier_confirmed_upi:
            if currency != "INR" or not method.upi_id:
                raise ValidationError("An active UPI ID and an INR bill are required.")
            method.upi_id_validator(method.upi_id)
            if row.get("upi_received") is not True:
                raise ValidationError("Confirm that the UPI payment has been received.")
            reference = ""
        elif method.category != "cash":
            if not merchant or not re.fullmatch(r"[A-Za-z0-9._:-]{1,150}", reference):
                raise ValidationError("A configured electronic payment method and provider reference are required.")
            reference = reference.upper()
            confirmation = PaymentConfirmation.objects.select_for_update().filter(
                merchant=merchant, reference=reference, organisation_id=order.organisation_id,
                outlet_id=order.outlet_id, payment_type=method, order_id=order.public_id,
                amount=paid, currency=currency,
            ).first()
            if not confirmation:
                raise PaymentPending
            if confirmation.refunds.exists():
                raise ValidationError("This provider payment has a refund. Reconcile it before completing the sale.")
            if confirmation.pk in seen_confirmations or OrderPaymentMaster.objects.filter(confirmation=confirmation).exists():
                raise ValidationError("A provider reference can be used for only one payment.")
            seen_confirmations.add(confirmation.pk)
        result.append(dict(payment_type=method,method_name=method.name,method_category=method.category,
            amount=paid,reference=reference,confirmation=confirmation,cashier_confirmed_upi=cashier_confirmed_upi,cash_received=received if method.category=='cash' else None,
            change_given=received-paid if method.category=='cash' else None))
    if sum((r['amount'] for r in result),ZERO)!=total:
        raise ValidationError('Payment amounts must exactly equal the order total.')
    return result


def receipt(order, replay=False, *, invoice=None, payments=None, ticket=None):
    if payments is None:
        payments = list(order.payments.all())
    return JsonResponse({'ok':True,'replayed':replay,'id':str(order.public_id),'total':str(order.total),
        **receipt_info(order, invoice=invoice, ticket=ticket),'currency':order.currency,'completed_at':order.completed_at.isoformat(),
        'change':str(sum((p.change_given or ZERO for p in payments),ZERO)),
        'payments':[{'method':p.method_name,'amount':str(p.amount)} for p in payments]})


def conflict(message, safe=False):
    return JsonResponse({'ok':False,'error':message,'safe_to_edit':safe},status=409)



def checkout_fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def checkout_conflict(order):
    return JsonResponse({
        'ok': False,
        'already_completed': True,
        'id': str(order.public_id),
        'total': str(order.total),
        'receipt_url': receipt_info(order)['receipt_url'],
        'error': 'This order was already completed with different payment details. Do not collect again.',
    }, status=409)


@never_cache
@endpoint(require_POST)
def checkout_status(request, data):
    """Read the result of an exact checkout request without recording a sale."""
    public_id = uuid.UUID(text(data, 'id', 36))
    order = cashier_orders(request).filter(public_id=public_id).first()
    if not order or order.status in (OrderMaster.Status.DRAFT, OrderMaster.Status.HELD):
        return JsonResponse({'ok': True, 'state': 'unconfirmed', 'id': str(public_id)})
    if order.status != OrderMaster.Status.COMPLETED:
        return JsonResponse({
            'ok': False, 'closed_order': True, 'id': str(public_id),
            'error': 'This order is no longer open. Reconcile any money received.',
        }, status=409)
    if order.idempotency_key != public_id or order.checkout_fingerprint != checkout_fingerprint(data):
        return checkout_conflict(order)
    return receipt(order, True)


@endpoint(require_POST)
@retry_pos_write
def checkout(request,data):
    public_id=uuid.UUID(text(data,'id',36))
    # One stable identity per ticket, including retries and saved drafts.
    fingerprint = checkout_fingerprint(data)
    try:
        parsed_cart = parse_cart(data.get('items'))
    except ValidationError:
        # Report invalid input at the existing validation point, after ID/version checks.
        parsed_cart = None
    with measure_billing_transaction(request), transaction.atomic(), retryable_write_body():
        result = _complete_checkout(request, data, public_id, fingerprint, parsed_cart)
    if isinstance(result, JsonResponse):
        return result
    order, replayed, invoice, payments, ticket = result
    return receipt(order, replayed, invoice=invoice, payments=payments, ticket=ticket)


def _complete_checkout(request, data, public_id, fingerprint, parsed_cart):
    org, outlet = request.workspace_organisation, request.workspace_outlet
    # Outlet writes share ordering for drafts and kitchen stock reservations.
    # The customer and coupon locks below protect organisation-wide rules.
    org=OrganisationMaster.objects.get(pk=org.pk)
    outlet=OutletMaster.objects.select_for_update().get(pk=outlet.pk,organisation=org)
    if not org.is_active or not outlet.is_active:
        raise ValidationError('Organisation or outlet is no longer active.')
    order = cashier_orders(request).select_for_update().filter(public_id=public_id).first()
    if order:
        if order.status==OrderMaster.Status.COMPLETED:
            if order.idempotency_key==public_id and order.checkout_fingerprint==fingerprint:
                return order, True, None, None, None
            return checkout_conflict(order)
        if order.status not in (OrderMaster.Status.DRAFT,OrderMaster.Status.HELD):
            return JsonResponse({'ok':False,'error':'This order was cancelled or is no longer open. Reconcile any money received before starting another sale.', 'closed_order':True},status=409)
        if version(order)!=text(data,'version',64):
            return conflict('Draft changed. Recover its latest version before checkout.',True)
    elif text(data,'version',64):
        return conflict('Saved draft is unavailable.',True)
    else:
        order=OrderMaster(public_id=public_id,organisation=org,outlet=outlet,created_by=request.user)
    mode = text(data, "mode", 16)
    mode = MODES.get(mode, mode)
    if (mode == "dine_in" or data.get("table_id")) and not request.workspace_license.tables:
        raise PlanLimit("tables")
    order_has_saved_lines = order.pk is not None
    customer=None
    customer_id=text(data,'customer_id',19)
    if customer_id:
        if not re.fullmatch(r'[1-9][0-9]{0,18}',customer_id):
            raise ValidationError('Invalid customer.')
        customer=CustomerMaster.objects.select_for_update().filter(pk=customer_id,organisation=org,is_active=True).first()
        if not customer:
            raise ValidationError('Customer unavailable.')
    phone=customer.phone_number if customer else ''
    code=text(data,'code',24).upper()
    if code:
        # Same lock order as redeem_coupon. Lock before quoting to serialize usage checks.
        code_row=CouponCodeMaster.objects.select_for_update().filter(organisation=org,coupon__organisation=org,code=code).first()
        if not code_row:
            raise ValidationError('Invalid coupon.')
        CouponMaster.objects.select_for_update().get(pk=code_row.coupon_id,organisation=org)
    with measure_billing_stage(request, "pricing"):
        result=quote_cart(organisation=org,outlet=outlet,entries=data.get('items'),code=code,customer=phone,
            mode=mode, parsed_cart=parsed_cart)
    if not result['lines']:
        raise ValidationError('Add items before checkout.')
    if text(data,'quote_fingerprint',64)!=quote_fingerprint(result):
        return conflict('Bill changed. Review the refreshed quotation before collecting payment.',True)
    assign_table(order,data,result['mode'])
    sent = validate_sent(order, result['lines'])
    with measure_billing_stage(request, "stock_check"):
        checked_balances = check_stock(org, outlet, result['lines'], public_id)
    try:
        payments = parse_payments(order, data.get("payments"), result["total"], result["currency"])
    except PaymentPending:
        return JsonResponse({
            "ok": False, "payment_pending": True,
            "error": "Provider settlement has not been verified for this order and amount.",
        }, status=409)
    if any(row["method_category"] == "cash" for row in payments) and data.get("confirmed") is not True:
        raise ValidationError("Confirm that cash has been received.")
    order.customer=customer
    order.customer_snapshot={**customer_data(customer),'email':customer.email,'gstin':customer.gstin,'address':customer.address} if customer else {}
    order.seller_snapshot={'organisation':org.name,'outlet':outlet.name,'address':outlet.address,'outlet_code':outlet.code}
    if result['gst_registration_id']:
        registration=GSTRegistrationMaster.objects.get(pk=result['gst_registration_id'],organisation=org)
        order.seller_snapshot.update(gstin=registration.gstin,legal_name=registration.legal_name,registered_address=registration.registered_address,state_name=registration.state_name)
    order.mode=result['mode'];order.currency=result['currency'];order.billing_mode=result['billing_mode']
    order.price_mode='inclusive' if result['inclusive'] else 'exclusive'
    order.gst_registration_id=result['gst_registration_id'];order.coupon_code=code
    order.note=text(data,'note',2000);order.delivery_address=text(data,'address',2000)
    for field in ('subtotal','packaging','discount','gst_amount','cess_amount','total'):
        setattr(order,field,result[field])
    # Redeem before marking this order completed so first-order history excludes it.
    if code:
        redemption=redeem_coupon(organisation=org,outlet=outlet,code=code,bill_reference=str(public_id),
            bill_subtotal=result['subtotal'],cart_items=[{'item_id':l['item_id'],'quantity':'1','unit_price':l['subtotal']} for l in result['lines']],
            customer_reference=phone,is_first_order=first_order_eligible(org,phone),user=request.user)
        if redemption['discount_amount']!=result['discount']:
            raise ValidationError('Coupon changed; review the bill again.')
    validate_scope(order,data.get('local_supply_confirmed') is True)
    order.status=OrderMaster.Status.COMPLETED;order.completed_at=timezone.now()
    order.idempotency_key=public_id;order.checkout_fingerprint=fingerprint
    assign_number(order)
    order.full_clean()
    count_sale(request, order.completed_at)
    order.save()
    deduct_sale_stock(order, result['lines'], checked_balances=checked_balances)
    ticket = None
    if request.workspace_license.kitchen and enabled(org) and order.mode!='walk_in':
        ticket = send_delta(order, result['lines'], sent=sent)
    if order_has_saved_lines:
        order.lines.all().delete()
    lines = OrderItemMaster.objects.bulk_create([OrderItemMaster(order=order, **line) for line in result['lines']])
    recorded_payments = OrderPaymentMaster.objects.bulk_create(
        [OrderPaymentMaster(order=order, **row) for row in payments]
    )
    invoice = issue_invoice(order, local_confirmed=data.get('local_supply_confirmed') is True,
                            lines=lines, payments=recorded_payments, locked_order=True)
    events = [] if order_has_saved_lines else [activity.opened(order, request.user)]
    if ticket:
        events.append(activity.sent_event(order, request.user, ticket, result["lines"], sent))
    events.extend(activity.sale_events(order, request.user, recorded_payments, lines, invoice))
    activity.POSAction.objects.bulk_create(events)
    record_audit("checkout.completed", org.pk, request.user.pk, order.public_id)
    if any(row["method_category"] == "cash" for row in payments):
        record_audit("payment.cash_recorded", org.pk, request.user.pk, order.public_id)
    if any(row["cashier_confirmed_upi"] for row in payments):
        record_audit("payment.upi_cashier_confirmed", org.pk, request.user.pk, order.public_id)
    return order, False, invoice, recorded_payments, ticket


@endpoint(require_GET)
def completed(request,data):
    orders = cashier_orders(request).filter(status=OrderMaster.Status.COMPLETED).select_related(
        "invoice",
    ).prefetch_related("payments").order_by("-completed_at", "-pk")[:50]
    orders = list(orders)
    settings = print_settings(orders[0]) if orders else None
    return JsonResponse({'ok':True,'orders':[{**receipt_info(o, settings=settings),'id':str(o.public_id),'total':str(o.total),'currency':o.currency,
        'completed_at':o.completed_at.isoformat(),'payments':[{'method':p.method_name,'amount':str(p.amount)} for p in o.payments.all()], 'change':str(sum((p.change_given or ZERO for p in o.payments.all()),ZERO))} for o in orders]})
