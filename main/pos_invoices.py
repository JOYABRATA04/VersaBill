"""Invoice snapshots and browser receipt rendering. Never reprice historical sales."""
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID
from zoneinfo import ZoneInfo
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_http_methods
from . import pos_activity as activity
from .access_control import workspace_required
from .models import (InvoiceMaster, InvoiceSequenceMaster, OrderMaster, ReceiptDispatch,
                     OrganisationPaymentTypeMaster, OrganisationPrintSettingsMaster, OutletMaster)
from .printing import (
    get_print_preview_business_details, receipt_logo_source, resolve_print_values, sample_receipt,
)

CENT = Decimal('0.01')
ZERO = Decimal('0.00')


def financial_year(instant):
    date = timezone.localtime(instant, ZoneInfo('Asia/Kolkata')).date()
    start = date.year if date.month >= 4 else date.year - 1
    return f'{start}-{str(start+1)[-2:]}', f'{str(start)[-2:]}{str(start+1)[-2:]}'


def print_settings(order):
    return outlet_print_settings(order.organisation_id, order.outlet_id)


def outlet_print_settings(organisation_id, outlet_id):
    row = OutletMaster.objects.filter(pk=outlet_id, organisation_id=organisation_id).select_related(
        "organisation__print_settings", "print_settings",
    ).defer("address", "organisation__address", "organisation__pending_welcome_email").first()
    if row is None:
        raise ValidationError("Invalid print outlet.")
    base = getattr(row.organisation, "print_settings", None) or OrganisationPrintSettingsMaster()
    override = getattr(row, "print_settings", None)
    return resolve_print_values(base, override)


def printer_preferences(settings):
    return {key: settings[key] for key in ('print_method', 'paper_size', 'printer_name')}


def receipt_payment_methods(data, order=None):
    payments = data.get('payments')
    if payments is None and order is not None:
        # Some older invoices have no payment section in their snapshot.
        payments = order.payments.order_by('pk').values('method_name', 'method_category')

    categories = dict(OrganisationPaymentTypeMaster.CATEGORY_CHOICES)
    names = []
    for payment in payments or ():
        category = payment.get('method_category') or ''
        name = (payment.get('method_name') or '').strip() or categories.get(category, category)
        if name and name not in names:
            names.append(name)
    return names


def tax_components(gst, local):
    # Keep the original total tax exact; odd paisa assigned to SGST.
    if not local:
        return {'cgst':str(ZERO),'sgst':str(ZERO),'igst':str(ZERO),'unallocated_gst':str(gst)}
    cgst=(gst/2).quantize(CENT,rounding=ROUND_HALF_UP)
    return {'cgst':str(cgst),'sgst':str(gst-cgst),'igst':str(ZERO),'unallocated_gst':str(ZERO)}


def snapshot_value(row, field_name):
    value = getattr(row, field_name)
    if isinstance(value, Decimal):
        # Match MySQL's stored DecimalField scale, including zero values.
        places = row._meta.get_field(field_name).decimal_places
        value = value.quantize(Decimal(1).scaleb(-places))
        if not value:
            value = value.copy_abs()
    return '' if value is None else str(value)


def snapshot(order, local=False, *, lines=None, payments=None):
    fields=('item_name','quantity','stock_unit','unit_price','hsn_sac_code','tax_treatment','gst_rate','cess_rate','subtotal','packaging','discount','taxable_value','gst_amount','cess_amount','total')
    payment_fields=('method_name','method_category','amount','reference','cash_received','change_given')
    if lines is None:
        lines = order.lines.order_by('pk')
    if payments is None:
        payments = order.payments.order_by('pk')
    lines = [{field: snapshot_value(line, field) for field in fields} for line in lines]
    for line in lines:
        line.update(tax_components(Decimal(line['gst_amount']), local))
    payments = [{field: snapshot_value(payment, field) for field in payment_fields} for payment in payments]
    sums={f:str(sum((Decimal(line[f]) for line in lines),ZERO)) for f in ('taxable_value','cgst','sgst','igst','unallocated_gst')}
    return {'schema':1,'seller':order.seller_snapshot,'customer':order.customer_snapshot,'currency':order.currency,'mode':order.mode,'billing_mode':order.billing_mode,'price_mode':order.price_mode,'coupon':order.coupon_code,'completed_at':order.completed_at.isoformat(),'order_id':str(order.public_id),'order_number':display_number(order),'lines':lines,'payments':payments,'delivery_address':order.delivery_address, **sums, **{f:str(getattr(order,f)) for f in ('subtotal','packaging','discount','gst_amount','cess_amount','total')}}


def validate_scope(order, local_confirmed):
    if order.billing_mode!='gst':
        return False
    seller=order.seller_snapshot
    gstin=seller.get('gstin','')
    customer_gstin=order.customer_snapshot.get('gstin','')
    # Only local, counter supplies are supported in this release. Never infer delivery destination.
    if not local_confirmed or order.mode=='delivery' or not gstin or not seller.get('registered_address') or order.currency!='INR' or (customer_gstin and customer_gstin[:2]!=gstin[:2]):
        raise ValidationError('GST invoice requires confirmed local counter supply, INR, seller registered address and matching customer GST state. Delivery/interstate invoices are not supported yet.')
    if not customer_gstin and order.total>=Decimal('50000'):
        raise ValidationError('High-value unregistered-customer GST invoices require additional recipient details; not supported yet.')
    if customer_gstin and (not order.customer_snapshot.get('name') or not order.customer_snapshot.get('address')):
        raise ValidationError('Registered customer needs name and address before invoicing.')
    return True


@transaction.atomic
def issue_invoice(order, *, local_confirmed=False, lines=None, payments=None, locked_order=False):
    # Checkout already holds the existing order lock, or inserted the order
    # in its still-open transaction. Standalone issuance takes the same lock.
    if not locked_order:
        order = OrderMaster.objects.select_for_update().get(pk=order.pk)
    existing=InvoiceMaster.objects.filter(order=order).first()
    if existing:
        return existing
    if order.status!=OrderMaster.Status.COMPLETED or not order.completed_at:
        raise ValidationError('Only completed sales can receive an invoice.')
    local=validate_scope(order,local_confirmed)
    year,short=financial_year(order.completed_at)
    series='GST:'+order.seller_snapshot['gstin'] if local else 'NON_GST'
    data=snapshot(order, local, lines=lines, payments=payments)
    if local and (not data['lines'] or any(not line['hsn_sac_code'] or line['tax_treatment']!='taxable' for line in data['lines'])):
        raise ValidationError('GST invoice currently supports taxable classified items only. Bill of supply and mixed exempt items require a separate workflow.')
    seq,_=InvoiceSequenceMaster.objects.select_for_update().get_or_create(organisation_id=order.organisation_id,series_key=series,financial_year=year)
    seq.last_number+=1
    if seq.last_number>9999999999:
        raise ValidationError('Invoice sequence exhausted.')
    number=f'{"G" if local else "N"}{short}-{seq.last_number:04d}'
    seq.save(update_fields=['last_number'])
    data.update(reverse_charge=False if local else None,document_type='Tax invoice' if local else 'Sales receipt',place_of_supply=order.seller_snapshot.get('state_name','') if local else '',financial_year=year)
    invoice = InvoiceMaster.objects.create(order=order,sequence=seq,number=number,snapshot=data)
    if not locked_order:
        activity.invoice_event(order, None, invoice).save(force_insert=True)
    return invoice


from .services.order_numbering import display_number

def kitchen_print_job(order, ticket, settings):
    if not ticket or not settings['auto_print_kot']:
        return {}
    url = reverse('main:pos_receipt', kwargs={'order_id': order.public_id})
    return {
        'kot_url': f'{url}?outlet_id={order.outlet_id}&kot={ticket.pk}',
        **printer_preferences(settings),
    }


def receipt_info(order, *, settings=None, invoice=None, ticket=None):
    if invoice is None:
        invoice = getattr(order, "invoice", None)
    if settings is None:
        settings = print_settings(order)
    return {
        **kitchen_print_job(order, ticket, settings),
        'order_number': display_number(order),
        'business_date': order.business_date,
        'invoice_number': invoice.number if invoice else '',
        'receipt_url': reverse('main:pos_receipt', kwargs={'order_id': order.public_id}) + '?outlet_id=' + str(order.outlet_id),
        'auto_print': settings['auto_print_bill'],
        'allow_reprint': settings['allow_reprint'],
        **printer_preferences(settings),
    }


@workspace_required(permission='pos.use', require_outlet=True)
@require_GET
def printer_test(request):
    organisation = request.workspace_organisation
    outlet = request.workspace_outlet
    if request.GET.get('outlet_id') != str(outlet.pk):
        raise Http404('Outlet changed.')
    settings = outlet_print_settings(organisation.pk, outlet.pk)
    if request.GET.get('format') == 'preferences':
        response = JsonResponse(printer_preferences(settings))
        response['Cache-Control'] = 'private, no-store'
        return response
    return render(request, 'main/invoice_print.html', {
        'printer_test': True,
        'settings': settings,
        'receipt_logo_src': receipt_logo_source(settings['logo']),
        'payment_methods': ('Cash',),
        'data': {
            **sample_receipt(get_print_preview_business_details(organisation, outlet)),
            'document_type': 'Printer test',
        },
    })


@transaction.atomic
def report_receipt_dispatch(request, invoice):
    """Record the requesting user's outcome for a previously authorized print."""
    if invoice is None:
        raise Http404("Dispatch unavailable.")
    try:
        token = UUID(request.POST["dispatch"])
    except (ValueError, AttributeError):
        raise Http404("Dispatch unavailable.")
    state = request.POST.get("state")
    if state not in (ReceiptDispatch.State.DISPATCHED, ReceiptDispatch.State.UNCERTAIN):
        return JsonResponse({"error": "Invalid dispatch state."}, status=400)
    query = ReceiptDispatch.objects.filter(token=token, invoice=invoice, actor=request.user)
    updated = query.filter(state=ReceiptDispatch.State.AUTHORIZED).update(
        state=state, updated_at=timezone.now(),
    )
    if updated:
        dispatch = query.get()
        activity.receipt_event(invoice.order, request.user, invoice, dispatch, state,
                               dispatch.updated_at).save(force_insert=True)
    elif not query.filter(state=state).exists():
        raise Http404("Dispatch unavailable.")
    return JsonResponse({"ok": True})


def authorize_receipt_dispatch(invoice, actor, settings, *, automatic=False, bluetooth=False):
    with transaction.atomic():
        locked = InvoiceMaster.objects.select_for_update().get(pk=invoice.pk)
        duplicate = locked.print_requests > 0
        blocked = (
            duplicate and (automatic or not settings["allow_reprint"])
            or automatic and not settings["auto_print_bill"]
        )
        if blocked:
            return locked, duplicate, None
        locked.print_requests += 1
        locked.save(update_fields=["print_requests"])
        dispatch = ReceiptDispatch.objects.create(
            invoice=locked, actor=actor, channel="bluetooth" if bluetooth else "browser",
        )
        kind = activity.Kind.REPRINT if duplicate else activity.Kind.PRINT
        activity.receipt_event(invoice.order, actor, locked, dispatch, kind,
                               dispatch.created_at).save(force_insert=True)
        return locked, duplicate, dispatch


@never_cache
@workspace_required(permission='pos.use', require_outlet=True)
@require_http_methods(["GET", "POST"])
@xframe_options_sameorigin
def receipt_page(request, order_id):
    from .pos_drafts import cashier_orders

    if request.GET.get('outlet_id') != str(request.workspace_outlet.pk):
        raise Http404('Outlet changed.')
    if request.method == 'GET' and 'kot' in request.GET:
        token = request.GET['kot']
        if not token.isascii() or not token.isdecimal() or len(token) > 19:
            raise Http404
        order = cashier_orders(request).filter(
            public_id=order_id, status__in=[OrderMaster.Status.COMPLETED, OrderMaster.Status.HELD],
        ).select_related('outlet', 'dining_table').first()
        if not order:
            raise Http404
        settings = print_settings(order)
        ticket = order.kitchen_tickets.filter(pk=int(token)).first() if settings['auto_print_kot'] else None
        if not ticket:
            raise Http404
        activity.event(order, request.user, activity.Kind.KOT_VIEW,
                       details={"ticket": ticket.number}).save(force_insert=True)
        return render(request, 'main/kot_print.html', {
            'ticket': ticket, 'number': display_number(order), 'settings': settings,
            'embedded': request.GET.get('embedded') == '1',
        })
    order = cashier_orders(request).filter(public_id=order_id, status=OrderMaster.Status.COMPLETED).first()
    if not order:
        raise Http404('Sale unavailable.')
    invoice = InvoiceMaster.objects.filter(order=order).first()
    if invoice is not None:
        invoice.order = order  # Reuse the authorised order when recording a dispatch.
    if request.method == "POST" and request.POST.get("dispatch"):
        return report_receipt_dispatch(request, invoice)
    settings = print_settings(order)
    automatic = request.GET.get('auto') == '1'
    embedded = automatic and request.GET.get('embedded') == '1'
    bluetooth = request.method == 'POST' and request.GET.get('output') == 'bluetooth'
    if bluetooth and (
        not invoice or settings['print_method'] != 'automatic'
        or settings['printer_name'] == 'default'
        or settings['paper_size'] not in ('58mm', '80mm')
        or request.POST.get('paper_size') != settings['paper_size']
    ):
        return JsonResponse({'error': 'Print preferences changed or this is a historical receipt. Open the receipt to print.'}, status=409)

    printing = duplicate = blocked = False
    dispatch = None
    if request.method == 'POST':
        if invoice:
            invoice, duplicate, dispatch = authorize_receipt_dispatch(
                invoice, request.user, settings, automatic=automatic, bluetooth=bluetooth,
            )
            printing = dispatch is not None
            blocked = not printing
        else:
            # Historical orders have no invoice print ledger.
            printing = settings['allow_reprint'] and not automatic
            blocked = not printing
            if printing:
                activity.event(order, request.user, activity.Kind.REPRINT,
                               details={"legacy": True}).save(force_insert=True)
    if bluetooth:
        if blocked:
            return JsonResponse({'error': 'This print request was skipped. It may already have been sent, or outlet rules prevent it.'}, status=409)
        return JsonResponse({
            'copies': settings['number_of_copies'],
            'dispatch': str(dispatch.token),
            'duplicate': duplicate and settings['duplicate_watermark'],
        })

    # Historical sales stay receipts instead of acquiring new tax invoices.
    data = invoice.snapshot if invoice else snapshot(order)
    auto = request.method == 'GET' and automatic and settings['auto_print_bill'] and invoice and not invoice.print_requests
    response = render(request, 'main/invoice_print.html', {
        'order': order, 'invoice': invoice, 'data': data, 'settings': settings,
        'receipt_logo_src': receipt_logo_source(settings['logo']),
        'payment_methods': receipt_payment_methods(data, order),
        'legacy': not invoice, 'printing': printing, 'duplicate': duplicate,
        'blocked': blocked, 'auto': auto, 'embedded': embedded,
        'dispatch': dispatch,
        'latest_dispatch': invoice.dispatches.order_by('-pk').first() if invoice and dispatch is None else None,
    })
    response['Cache-Control'] = 'private, no-store'
    return response
