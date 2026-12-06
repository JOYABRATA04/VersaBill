"""Invoice snapshots and browser receipt rendering. Never reprice historical sales."""
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from .access_control import workspace_required
from .models import (InvoiceMaster, InvoiceSequenceMaster, OrderMaster,
                     OrganisationPrintSettingsMaster, OutletPrintSettingsMaster)

CENT = Decimal('0.01')
ZERO = Decimal('0.00')


def financial_year(instant):
    date = timezone.localtime(instant, ZoneInfo('Asia/Kolkata')).date()
    start = date.year if date.month >= 4 else date.year - 1
    return f'{start}-{str(start+1)[-2:]}', f'{str(start)[-2:]}{str(start+1)[-2:]}'


def print_settings(order):
    base = OrganisationPrintSettingsMaster.objects.filter(organisation_id=order.organisation_id).first() or OrganisationPrintSettingsMaster()
    override = OutletPrintSettingsMaster.objects.filter(outlet_id=order.outlet_id).first()
    fields = ('bill_type','paper_size','template_style','header_message','footer_message','show_address','show_gstin','show_customer','show_tax','print_method','printer_name','auto_print_bill','number_of_copies','allow_reprint','duplicate_watermark')
    result = {f: getattr(override,f) if override and getattr(override,f) is not None else getattr(base,f) for f in fields}
    logo = override.logo if override and override.logo else (None if override and override.remove_organisation_logo else base.logo)
    result['logo_url'] = logo.url if logo else ''
    if result['paper_size'] not in ('58mm','80mm','A4','A5'):
        result['paper_size']='80mm'
    result['number_of_copies']=max(1,min(5,result['number_of_copies']))
    return result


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
def issue_invoice(order, *, local_confirmed=False, lines=None, payments=None):
    # The order and invoice series rows protect issuance and numbering.
    order=OrderMaster.objects.select_for_update().get(pk=order.pk)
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
    return InvoiceMaster.objects.create(order=order,sequence=seq,number=number,snapshot=data)


from .services.order_numbering import display_number

def receipt_info(order, *, settings=None, invoice=None):
    if invoice is None:
        invoice = getattr(order, "invoice", None)
    if settings is None:
        settings = print_settings(order)
    return {'order_number':display_number(order), 'business_date':order.business_date, 'invoice_number':invoice.number if invoice else '', 'receipt_url':reverse('main:pos_receipt',kwargs={'order_id':order.public_id})+'?outlet_id='+str(order.outlet_id), 'auto_print':settings['auto_print_bill'], 'allow_reprint':settings['allow_reprint']}


@workspace_required(permission='pos.use',require_outlet=True)
@require_http_methods(["GET", "POST"])
def receipt_page(request,order_id):
    from .pos_drafts import cashier_orders

    if request.GET.get('outlet_id')!=str(request.workspace_outlet.pk):
        raise Http404('Outlet changed.')
    order = cashier_orders(request).filter(public_id=order_id, status=OrderMaster.Status.COMPLETED).first()
    if not order:
        raise Http404('Sale unavailable.')
    invoice=InvoiceMaster.objects.filter(order=order).first()
    # Historical Step 05 sales are receipts only. Never silently backdate tax invoices.
    data=invoice.snapshot if invoice else snapshot(order)
    settings=print_settings(order)
    printing=False
    duplicate=False
    blocked=False
    if request.method=='POST':
        if invoice:
            with transaction.atomic():
                invoice=InvoiceMaster.objects.select_for_update().get(pk=invoice.pk)
                duplicate=invoice.print_requests>0
                if duplicate and not settings['allow_reprint']:
                    blocked=True
                else:
                    invoice.print_requests+=1
                    invoice.save(update_fields=['print_requests'])
                    printing=True
        else:
            # Legacy receipts have no print ledger; restrict to outlets permitting reprints.
            printing=settings['allow_reprint']
            blocked=not printing
    response=render(request,'main/invoice_print.html',{'order':order,'invoice':invoice,'data':data,'settings':settings,'legacy':not invoice,'printing':printing,'duplicate':duplicate,'blocked':blocked,'auto':request.method=='GET' and request.GET.get('auto')=='1' and settings['auto_print_bill'] and invoice and not invoice.print_requests})
    response['Cache-Control']='private, no-store'
    return response
