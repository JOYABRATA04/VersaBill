"""Read-only invoice register and policy-aware printing of issued snapshots."""
from datetime import date, timedelta, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.db.models import Q, Sum, Count, OuterRef, Subquery, DecimalField, F, Value
from django.db.models.functions import Coalesce, Greatest
from django.core.paginator import Paginator
from django.http import HttpResponse, Http404
from django.shortcuts import render, get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from .csv_exports import bounded_csv_export, MAX_EXPORT_ROWS, export_limit_response, export_window, stream_csv
from .access_control import workspace_required, has_permission
from .models import InvoiceMaster, OrderMaster, OrderPaymentMaster
from .pos_invoices import authorize_receipt_dispatch, report_receipt_dispatch, print_settings, receipt_payment_methods
from .printing import receipt_logo_source
from .services.order_numbering import display_number

ZERO = Decimal('0.00')
TZ = ZoneInfo('Asia/Kolkata')
MONEY = DecimalField(max_digits=18, decimal_places=2)


def invoice_scope(request):
    ids = (request.workspace_outlets.values_list('pk', flat=True)
           if request.workspace_organisation_scope else [request.workspace_outlet.pk])
    return InvoiceMaster.objects.filter(order__organisation=request.workspace_organisation,
        sequence__organisation=request.workspace_organisation, order__outlet_id__in=ids,
        order__status=OrderMaster.Status.COMPLETED)


def with_balances(qs):
    payments = OrderPaymentMaster.objects.filter(order_id=OuterRef('order_id')).order_by().values('order_id').annotate(amount=Sum('amount')).values('amount')
    return qs.annotate(paid=Coalesce(Subquery(payments, output_field=MONEY), Value(ZERO, output_field=MONEY))).annotate(
        balance=Greatest(F('order__total')-F('paid'), Value(ZERO, output_field=MONEY), output_field=MONEY))


def safe_csv(value):
    s = str(value if value is not None else '')
    return "'"+s if s.lstrip().startswith(('=', '+', '-', '@')) or s.startswith(('\t','\r','\n')) else s


def row_values(invoice):
    data = invoice.snapshot or {}
    customer = data.get('customer') or {}
    invoice.customer_label = customer.get('name') or customer.get('phone') or 'Walk-in customer'
    invoice.order_label = data.get('order_number') or display_number(invoice.order)
    invoice.document_label = data.get('document_type') or ('Tax invoice' if invoice.order.billing_mode == 'gst' else 'Sales receipt')
    return invoice


def csv_row(invoice):
    row_values(invoice)
    return [safe_csv(value) for value in (
        invoice.number, invoice.issued_at.astimezone(TZ).isoformat(), invoice.order.outlet.name,
        invoice.customer_label, invoice.order_label, invoice.order.currency, invoice.order.total,
        invoice.paid, invoice.balance, 'Pending' if invoice.balance else 'Paid',
    )]


@never_cache
@workspace_required(permission='finance.view', allow_organisation_scope=True)
@require_GET
@bounded_csv_export
def invoices(request):
    base = with_balances(invoice_scope(request))
    q = request.GET.get('q','').strip()[:180]
    status = request.GET.get('status','all')
    start, end = request.GET.get('start',''), request.GET.get('end','')
    can_export = request.workspace_membership.role.code in ("owner", "admin")
    export = request.GET.get("export") == "1"
    if export and not can_export:
        return HttpResponse("Export requires organisation administrator access.", status=403)
    error = ''
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
        if export:
            first, last = export_window(first, last, datetime.now(TZ).date())
        if first and last and first > last:
            raise ValueError
        if first:
            base = base.filter(issued_at__gte=datetime.combine(first,time.min,TZ))
        if last:
            base = base.filter(issued_at__lt=datetime.combine(last+timedelta(days=1),time.min,TZ))
    except (ValueError, OverflowError):
        error = 'Enter a valid date range. The start date must not be after the end date.'
        base = base.none()
    filtered = base
    if q:
        lookup = Q(number__icontains=q) | Q(order__customer_snapshot__name__icontains=q) | Q(order__customer_snapshot__phone__icontains=q) | Q(snapshot__customer__name__icontains=q) | Q(snapshot__customer__phone__icontains=q)
        if q.lstrip('#').isdecimal() and len(q.lstrip('#')) <= 18:
            lookup |= Q(order__order_number=int(q.lstrip('#')))
        filtered = filtered.filter(lookup)
    if status == 'paid':
        filtered = filtered.filter(balance=0)
    elif status == 'pending':
        filtered = filtered.filter(balance__gt=0)
    else:
        status = 'all'
    filtered = filtered.select_related('order__outlet').only(
        'number', 'issued_at', 'snapshot', 'order__outlet__name', 'order__order_number',
        'order__billing_mode', 'order__currency', 'order__total',
    ).order_by('-issued_at', '-pk')
    if export:
        if error:
            return HttpResponse("Choose a valid export range of at most 366 days.", status=400)
        if filtered.order_by().values("pk")[:MAX_EXPORT_ROWS + 1].count() > MAX_EXPORT_ROWS:
            return export_limit_response()
        rows = (csv_row(invoice) for invoice in filtered[:MAX_EXPORT_ROWS].iterator(chunk_size=500))
        return stream_csv("versabill-invoices.csv", ['Invoice','Issued (IST)','Outlet','Customer','Order','Currency','Total','Paid','Outstanding','Status'], rows)
    totals = list(base.order_by().values('order__currency').annotate(
        collected=Sum('paid'), outstanding=Sum('balance'), invoiced=Sum('order__total'),
        gst=Sum('order__gst_amount'), cess=Sum('order__cess_amount'),
        documents=Count('pk'), paid_documents=Count('pk', filter=Q(balance=0))).order_by('order__currency'))
    # Separate currencies; include outlets without issued invoices in comparison.
    comparison = []
    if request.workspace_organisation_scope:
        outlets = [{'pk': row.pk, 'name': row.name} for row in request.workspace_outlets]
        rows = list(base.order_by().values('order__outlet_id', 'order__currency').annotate(
            documents=Count('pk'), invoiced=Sum('order__total'), collected=Sum('paid'),
            outstanding=Sum('balance'), gst=Sum('order__gst_amount'), cess=Sum('order__cess_amount')))
        grouped = {(r['order__outlet_id'], r['order__currency']): r for r in rows}
        for t in totals:
            currency = t['order__currency']
            maximum = max((r['invoiced'] for r in rows if r['order__currency'] == currency), default=ZERO)
            values = []
            for outlet in outlets:
                row = grouped.get((outlet['pk'], currency), dict(documents=0, invoiced=ZERO, collected=ZERO, outstanding=ZERO, gst=ZERO, cess=ZERO))
                values.append(dict(row, name=outlet['name'], share=round(row['invoiced'] / maximum * 100, 2) if maximum else ZERO))
            comparison.append(dict(currency=currency, outlets=values))
        if not totals:
            comparison.append(dict(currency='', outlets=[dict(name=o['name'], documents=0, invoiced=ZERO, collected=ZERO, outstanding=ZERO, gst=ZERO, cess=ZERO, share=ZERO) for o in outlets]))
    paid_count = sum(row['paid_documents'] for row in totals)
    count = sum(row['documents'] for row in totals)
    pending = count - paid_count
    paginator = Paginator(filtered, 25)
    if status == 'all' and not q:
        paginator.count = count
    page = paginator.get_page(request.GET.get('page'))
    page.object_list = [row_values(i) for i in page.object_list]
    detail = None
    if request.GET.get('invoice'):
        key = request.GET['invoice']
        if key.isascii() and key.isdigit() and len(key) <= 18:
            detail = with_balances(invoice_scope(request)).select_related('order','order__outlet').filter(pk=key).first()
        if detail:
            row_values(detail)
        else:
            error = 'Invoice not available in the current workspace.'
    params = request.GET.copy()
    for key in ('page','invoice','export'):
        params.pop(key,None)
    return render(request,'main/invoices.html',dict(page_name='invoices',page=page, totals=totals,comparison=comparison,paid_count=paid_count,count=count,pending=pending,q=q,status=status,start=start,end=end,detail=detail,error=error,can_export=can_export,filters=params.urlencode(),can_print=has_permission(request.workspace_membership,'invoices.print')))


@never_cache
@workspace_required(permission='finance.view', allow_organisation_scope=True)
@require_http_methods(['GET','POST'])
def invoice_print(request, invoice_id):
    if not has_permission(request.workspace_membership, 'invoices.print'):
        return HttpResponse('Invoice printing permission required.', status=403)
    invoice = get_object_or_404(invoice_scope(request).select_related('order'),pk=invoice_id)
    if request.method == "POST" and request.POST.get("dispatch"):
        return report_receipt_dispatch(request, invoice)
    order = invoice.order
    settings = print_settings(order)
    duplicate = invoice.print_requests > 0
    dispatch = None
    blocked = False
    if request.method == "POST":
        invoice, duplicate, dispatch = authorize_receipt_dispatch(invoice, request.user, settings)
        blocked = dispatch is None
    return render(request, 'main/invoice_print.html', {
        'order': order, 'invoice': invoice, 'data': invoice.snapshot, 'settings': settings,
        'receipt_logo_src': receipt_logo_source(settings['logo']),
        'payment_methods': receipt_payment_methods(invoice.snapshot, order),
        'legacy': False, 'printing': dispatch is not None, 'duplicate': duplicate, 'blocked': blocked, 'auto': False,
        'dispatch': dispatch,
        'latest_dispatch': invoice.dispatches.order_by('-pk').first() if dispatch is None else None,
    })
