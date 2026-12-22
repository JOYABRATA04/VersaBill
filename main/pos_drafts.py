"""Outlet-scoped draft persistence; no payment or redemption side effects."""
import json
import random
import re
import uuid
from collections import Counter
from contextlib import contextmanager
from functools import wraps
from time import monotonic, sleep
from django.core.exceptions import ValidationError
from django.db import connection, transaction, IntegrityError, OperationalError
from django.http import JsonResponse
from django.db.models import Exists, OuterRef, Q
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from . import pos_activity as activity
from .timing import measure_billing_transaction
from .access_control import PlanLimit, has_permission, plan_denied, workspace_required
from .models import CustomerMaster, OrderMaster, OrderItemMaster, OutletMaster, KitchenTicketMaster
from .services.order_numbering import assign_number, display_number
from .services.restaurant import assign_table, validate_sent, send_delta, enabled, sent_quantities
from .services.stock import check_stock
from .services.pricing import quote_cart, MODES, catalogue



MYSQL_CONTENTION_CODES = (1205, 1213)
WRITE_RETRY_WINDOW = 2.0


class RolledBackPOSWrite(Exception):
    def __init__(self, original):
        self.original = original


@contextmanager
def retryable_write_body():
    """Mark contention raised by the body, before the commit is attempted."""
    try:
        yield
    except OperationalError as error:
        if connection.vendor == 'mysql' and error.args and error.args[0] in MYSQL_CONTENTION_CODES:
            raise RolledBackPOSWrite(error) from error
        raise


def retry_pos_write(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        deadline = monotonic() + WRITE_RETRY_WINDOW
        for attempt in range(2):
            try:
                return view(*args, **kwargs)
            except RolledBackPOSWrite as failure:
                # The marked atomic block has already exited. Never retry inside
                # another transaction or retry an error from COMMIT itself.
                delay = random.uniform(0.05, 0.10)
                if attempt or connection.in_atomic_block or monotonic() + delay >= deadline:
                    raise failure.original from None
                sleep(delay)
    return wrapped


def endpoint(method):
    def decorate(fn):
        @workspace_required(permission='pos.use', require_outlet=True, api=True)
        @method
        @wraps(fn)
        def handler(request):
            try:
                if request.method == 'POST':
                    if len(request.body) > 65536:
                        raise ValidationError('Request too large.')
                    data = json.loads(request.body)
                    if not isinstance(data, dict):
                        raise ValidationError('Invalid request.')
                else:
                    data = request.GET
                if str(data.get('outlet_id', '')) != str(request.workspace_outlet.pk):
                    return JsonResponse({'ok':False,'error':'Outlet changed. Reload POS.'}, status=409)
                return fn(request, data)
            except PlanLimit as exc:
                return plan_denied(request, exc.args[0])
            except ValidationError as exc:
                return JsonResponse({'ok':False,'error':'; '.join(exc.messages)}, status=400)
            except (ValueError, TypeError, OverflowError, OutletMaster.DoesNotExist):
                return JsonResponse({'ok':False,'error':'Invalid request.'}, status=400)
            except IntegrityError:
                return JsonResponse({'ok':False,'error':'Conflicting record. Reload and retry.'}, status=409)
            except OperationalError as exc:
                if exc.args and exc.args[0] in MYSQL_CONTENTION_CODES:
                    response = JsonResponse({"ok": False, "error": "The store is busy. Retry the same request."}, status=503)
                    response["Retry-After"] = "1"
                    return response
                raise
        return handler
    return decorate


def text(data, key, limit):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value)>limit:
        raise ValidationError(f'Invalid {key}.')
    return value.strip()


def normalize_phone(value):
    value = re.sub(r'[ ()-]', '', value)
    if re.fullmatch(r'[6-9][0-9]{9}', value):
        value = '+91'+value
    elif re.fullmatch(r'91[6-9][0-9]{9}', value):
        value = '+'+value
    if not re.fullmatch(r'\+[1-9][0-9]{7,14}', value):
        raise ValidationError('Enter a valid Indian mobile or international phone with country code.')
    return value


def customer_data(customer):
    return {'id':str(customer.pk),'name':customer.name,'phone':customer.phone_number}


@endpoint(require_GET)
def customers(request, data):
    q = text(data, 'q', 180)
    if len(q)<2:
        return JsonResponse({'ok':True,'customers':[]})
    qs = CustomerMaster.objects.filter(organisation=request.workspace_organisation,is_active=True)
    if has_permission(request.workspace_membership, "customers.view"):
        qs = qs.filter(Q(name__icontains=q) | Q(phone_number__icontains=q))
    else:
        try:
            qs = qs.filter(phone_number=normalize_phone(q))
        except ValidationError:
            return JsonResponse({"ok": True, "customers": []})
    return JsonResponse({"ok": True, "customers": [customer_data(c) for c in qs.only('name', 'phone_number').order_by('name', 'pk')[:20]]})


@endpoint(require_POST)
def create_customer(request, data):
    phone = normalize_phone(text(data,'phone',40))
    name = text(data,'name',180)
    with transaction.atomic():
        customer, created = CustomerMaster.objects.get_or_create(organisation=request.workspace_organisation,phone_number=phone,defaults={'name':name})
        if not customer.is_active:
            raise ValidationError('This customer is inactive. Ask a manager.')
    return JsonResponse({'ok':True,'customer':customer_data(customer),'created':created})


def cashier_orders(request):
    scoped = OrderMaster.objects.filter(
        organisation=request.workspace_organisation, outlet=request.workspace_outlet,
    )
    if has_permission(request.workspace_membership, "orders.edit"):
        kitchen_orders = scoped.filter(kitchen_tickets__isnull=False).values("pk")
        return scoped.filter(Q(created_by=request.user) | Q(dining_table__isnull=False) | Q(pk__in=kitchen_orders))
    return scoped.filter(created_by=request.user)


def order_scope(request):
    return cashier_orders(request).filter(status__in=["draft", "held"])


def version(order):
    return order.updated_at.isoformat()


@endpoint(require_POST)
@retry_pos_write
def save_draft(request, data):
    org, outlet = request.workspace_organisation, request.workspace_outlet
    public_id = uuid.UUID(text(data,'id',36))
    expected = text(data,'version',64)
    status = text(data,'status',16)
    if status not in ('draft','held'):
        raise ValidationError('Invalid draft status.')
    send_to_kitchen = data.get('send_kot', False)
    if not isinstance(send_to_kitchen, bool):
        raise ValidationError('Invalid kitchen request.')
    # Only an explicit send may create an unpaid ticket, including for Walk-in.
    if send_to_kitchen and not request.workspace_license.kitchen:
        raise PlanLimit("kitchen")
    if send_to_kitchen and not enabled(org) and request.workspace_subscription.status != "trial":
        raise ValidationError('Kitchen ordering unavailable.')
    customer_id = text(data,'customer_id',20)
    customer = None
    if customer_id:
        if not re.fullmatch(r'[1-9][0-9]{0,18}',customer_id):
            raise ValidationError('Invalid customer.')
        customer = CustomerMaster.objects.filter(pk=customer_id,organisation=org,is_active=True).first()
        if not customer:
            raise ValidationError('Customer unavailable.')
    code = text(data,'code',24).upper()
    mode = text(data,'mode',16)
    if (MODES.get(mode, mode) == "dine_in" or data.get("table_id")) and not request.workspace_license.tables:
        raise PlanLimit("tables")
    note = text(data,'note',2000)
    address = text(data,'address',2000)
    # Drafts are quoted afresh, not trusted client monetary values.
    result = quote_cart(organisation=org,outlet=outlet,entries=data.get('items'),code=code,customer=customer.phone_number if customer else '',mode=MODES.get(mode,mode))
    if not result['lines']:
        raise ValidationError('Add items before saving an order.')
    lines = result['lines']
    line_fields = tuple(lines[0])
    expected_lines = Counter(tuple(line[name] for name in line_fields) for line in lines)
    with measure_billing_transaction(request), transaction.atomic(), retryable_write_body():
        OutletMaster.objects.select_for_update().only('pk').get(pk=outlet.pk, organisation=org, is_active=True)
        order = order_scope(request).select_for_update().filter(public_id=public_id).first()
        if order is None:
            if expected or OrderMaster.objects.filter(organisation=org, outlet=outlet, public_id=public_id).exists():
                return JsonResponse({'ok':False,'error':'Draft unavailable. Recover it from the order list.'},status=409)
            order = OrderMaster(public_id=public_id,organisation=org,outlet=outlet,created_by=request.user)
        elif version(order)!=expected:
            return JsonResponse({'ok':False,'error':'Draft changed in another tab. Recover the latest version.'},status=409)
        previous_status = order.status if order.pk else None
        previous_table_id = order.dining_table_id
        assign_table(order, data, result['mode'])
        sent = validate_sent(order, lines)
        if send_to_kitchen:
            check_stock(org, outlet, lines, public_id)
        if send_to_kitchen or sent:
            status = 'held'

        fields = {
            'status': status,
            'customer_id': customer.pk if customer else None,
            'customer_snapshot': customer_data(customer) if customer else {},
            'mode': result['mode'],
            'currency': result['currency'],
            'billing_mode': result['billing_mode'],
            'price_mode': 'inclusive' if result['inclusive'] else 'exclusive',
            'gst_registration_id': result['gst_registration_id'],
            'coupon_code': code,
            'note': note,
            'delivery_address': address,
        }
        fields.update({name: result[name] for name in (
            'subtotal', 'packaging', 'discount', 'gst_amount', 'cess_amount', 'total'
        )})
        changed_fields = {name: value for name, value in fields.items() if getattr(order, name) != value}
        existing = order.pk is not None
        lines_changed = not existing or Counter(order.lines.values_list(*line_fields)) != expected_lines

        order_changed = (
            lines_changed or bool(changed_fields) or order.dining_table_id != previous_table_id
            or order.order_number is None
        )
        if order_changed:
            for name, value in changed_fields.items():
                setattr(order, name, value)
            assign_number(order)
            order.full_clean()
            order.save()

        if lines_changed:
            if existing:
                order.lines.all().delete()
            OrderItemMaster.objects.bulk_create([OrderItemMaster(order=order, **line) for line in lines])
        ticket = send_delta(order, lines, sent=sent) if send_to_kitchen else None
        if ticket is not None and not order_changed:
            order.save(update_fields=['updated_at'])
        if order_changed:
            changes = set(changed_fields)
            if order.dining_table_id != previous_table_id:
                changes.add("table")
            if lines_changed:
                changes.add("items")
            activity.saved(order, request.user, previous_status, changes, lines, lines_changed, ticket, sent)
        elif ticket:
            activity.sent_event(order, request.user, ticket, lines, sent).save(force_insert=True)
    job = {}
    if ticket:
        from .pos_invoices import kitchen_print_job, print_settings
        job = kitchen_print_job(order, ticket, print_settings(order))
    return JsonResponse({**job,'ok':True,'id':str(order.public_id),'version':version(order),'order_number':display_number(order),'total':str(order.total),'kot_id':ticket.pk if ticket else None})


@never_cache
@endpoint(require_GET)
def drafts(request,data):
    rows = order_scope(request).select_related('customer', 'dining_table').only(
        'public_id', 'order_number', 'business_date', 'status', 'updated_at', 'total', 'currency', 'mode',
        'customer__name', 'customer__phone_number', 'customer__organisation_id',
        'dining_table__name', 'dining_table__outlet_id',
    ).annotate(
        sent_to_kitchen=Exists(KitchenTicketMaster.objects.filter(order_id=OuterRef('pk'))),
    ).order_by('-updated_at', 'pk')[:100]
    return JsonResponse({"ok": True, "orders": [{
        "id": str(order.public_id), "order_number": display_number(order),
        "business_date": order.business_date, "status": order.status, "version": version(order),
        "customer": (order.customer.name or order.customer.phone_number) if order.customer and order.customer.organisation_id == request.workspace_organisation.pk else "Walk-in",
        "total": str(order.total), "currency": order.currency, "mode": order.mode,
        "table": order.dining_table.name if order.dining_table_id and order.dining_table.outlet_id == request.workspace_outlet.pk else "",
        "sent_to_kitchen": order.sent_to_kitchen,
    } for order in rows]})


@never_cache
@endpoint(require_GET)
def recover(request,data):
    with transaction.atomic():
        order=order_scope(request).select_for_update().filter(public_id=uuid.UUID(text(data,'id',36))).first()
        if not order:
            return JsonResponse({'ok':False,'error':'Draft not found.'},status=404)
        lines = list(order.lines.only("item_id", "item_name", "unit_price", "stock_unit", "quantity"))
        sent = sent_quantities(order)
        available = dict(catalogue(request.workspace_organisation, request.workspace_outlet)
                         .filter(pk__in=[line.item_id for line in lines]).order_by().values_list("pk", "image_url"))
        customer = order.customer
        customer_ok = customer and customer.is_active and customer.organisation_id == request.workspace_organisation.pk
        items = [{
            "id": str(line.item_id), "name": line.item_name, "price": str(line.unit_price),
            "unit": line.stock_unit, "qty": str(line.quantity), "sent": str(sent.get(line.item_id, 0)),
            "image": available.get(line.item_id, ""),
            "available": line.item_id in available,
        } for line in lines]
        entry = activity.event(order, request.user, activity.Kind.RECOVERED)
        response = JsonResponse({'ok':True,'order':{'id':str(order.public_id),'order_number':display_number(order),'version':version(order),'status':order.status,'mode':order.mode,'table_id':order.dining_table_id,'customer':customer_data(customer) if customer_ok else None,'customer_unavailable':bool(customer and not customer_ok),'code':order.coupon_code,'note':order.note,'address':order.delivery_address,'items':items}})
    # Release the read lock before the journal INSERT takes an outlet FK
    # lock. Checkout acquires the same locks in outlet-first order.
    entry.save(force_insert=True)
    return response


@endpoint(require_POST)
def cancel_draft(request,data):
    with transaction.atomic():
        # Follow checkout lock ordering before journalling the cancellation.
        OutletMaster.objects.select_for_update().only("pk").get(
            pk=request.workspace_outlet.pk, organisation=request.workspace_organisation,
        )
        candidates = order_scope(request)
        if data.get('empty_bill') is True:
            candidates = candidates.filter(created_by=request.user, status=OrderMaster.Status.DRAFT)
        order=candidates.select_for_update().filter(public_id=uuid.UUID(text(data,'id',36))).first()
        if not order or version(order)!=text(data,'version',64):
            return JsonResponse({'ok':False,'error':'Draft changed or unavailable.'},status=409)
        if order.kitchen_tickets.exists():
            raise ValidationError('Cannot cancel a sent kitchen order; manager reconciliation required.')
        order.status=OrderMaster.Status.CANCELLED
        order.save(update_fields=['status','updated_at'])
        activity.event(order, request.user, activity.Kind.CANCELLED, key=f"cancel:{order.pk}",
                       details={"empty_bill": data.get("empty_bill") is True}).save(force_insert=True)
    return JsonResponse({'ok':True})
