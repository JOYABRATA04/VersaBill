"""Read-only payment reporting for the authorized workspace."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.core.paginator import Paginator
from django.db.models import Count, Sum, Q
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from .csv_exports import bounded_csv_export, MAX_EXPORT_ROWS, export_limit_response, export_window, stream_csv
from .access_control import workspace_required
from .models import OrderPaymentMaster, OrderMaster, OrganisationPaymentTypeMaster, PaymentConfirmation

TZ = ZoneInfo('Asia/Kolkata')
ZERO = Decimal('0.00')


def payment_scope(request):
    ids = (request.workspace_outlets.values_list('pk', flat=True)
           if request.workspace_organisation_scope else [request.workspace_outlet.pk])
    return OrderPaymentMaster.objects.filter(order__organisation=request.workspace_organisation,
        order__outlet_id__in=ids, order__status=OrderMaster.Status.COMPLETED,
        payment_type__organisation=request.workspace_organisation)


def summary(qs):
    rows = list(
        qs.order_by()
        .values("order__currency")
        .annotate(
            collected_total=Sum("amount"),

            transactions=Count("pk"),

            orders=Count(
                "order_id",
                distinct=True,
            ),

            cash=Sum(
                "amount",
                filter=Q(method_category="cash"),
            ),

            upi=Sum(
                "amount",
                filter=Q(method_category="upi"),
            ),

            tendered=Sum(
                "cash_received",
                filter=Q(method_category="cash"),
            ),

            change=Sum(
                "change_given",
                filter=Q(method_category="cash"),
            ),

            cash_recorded=Sum(
                "amount",
                filter=Q(
                    method_category="cash",
                    cash_received__isnull=False,
                ),
            ),

            cash_missing=Count(
                "pk",
                filter=Q(
                    method_category="cash",
                    cash_received__isnull=True,
                ),
            ),
        )
        .order_by("order__currency")
    )

    # Preserve compatibility with the existing
    # template and payment reporting functions.
    for row in rows:
        row["amount"] = row.pop("collected_total")

    return rows

def customer_label(p):
    customer = p.order.customer_snapshot or {}
    return customer.get('name') or customer.get('phone') or customer.get('phone_number') or 'Walk-in customer'


def decorate(p):
    p.customer_label = customer_label(p)
    return p


def safe_csv(value):
    s = str(value if value is not None else '')
    return "'" + s if s.lstrip().startswith(('=', '+', '-', '@')) or s.startswith(('\t','\r','\n')) else s


@never_cache
@workspace_required(permission='finance.view', allow_organisation_scope=True)
@require_GET
@bounded_csv_export
def payments(request):
    scope = payment_scope(request)
    base = scope
    q = request.GET.get('q', '').strip()[:180]
    start, end = request.GET.get('start', ''), request.GET.get('end', '')
    method = request.GET.get('method', '')
    methods = OrganisationPaymentTypeMaster.CATEGORY_CHOICES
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
            base = base.filter(created_at__gte=datetime.combine(first, time.min, TZ))
        if last:
            base = base.filter(created_at__lt=datetime.combine(last + timedelta(days=1), time.min, TZ))
    except (ValueError, OverflowError):
        error = 'Enter a valid date range.'
        base = base.none()
    filtered = base
    if method in dict(methods):
        filtered = filtered.filter(method_category=method)
    else:
        method = ''
    if q:
        lookup = Q(reference__icontains=q) | Q(method_name__icontains=q) | Q(order__invoice__number__icontains=q) | Q(order__customer_snapshot__name__icontains=q) | Q(order__customer_snapshot__phone__icontains=q) | Q(order__customer_snapshot__phone_number__icontains=q)
        if q.lstrip('#').isascii() and q.lstrip('#').isdigit() and len(q.lstrip('#')) <= 18:
            lookup |= Q(order__order_number=int(q.lstrip('#'))) | Q(pk=int(q.lstrip('#')))
        filtered = filtered.filter(lookup)
    filtered = filtered.select_related('order__outlet', 'order__invoice').only(
        'method_name', 'method_category', 'amount', 'reference', 'confirmation_id', 'cashier_confirmed_upi',
        'cash_received', 'change_given', 'created_at', 'order__order_number', 'order__currency',
        'order__customer_snapshot', 'order__outlet__name', 'order__invoice__number',
    ).order_by('-created_at', '-pk')
    if export:
        if error:
            return HttpResponse("Choose a valid export range of at most 366 days.", status=400)
        if filtered.order_by().values("pk")[:MAX_EXPORT_ROWS + 1].count() > MAX_EXPORT_ROWS:
            return export_limit_response()
        rows = ([safe_csv(value) for value in (
            payment.pk, payment.created_at.astimezone(TZ).isoformat(), payment.order.outlet.name,
            payment.order.order_number, getattr(getattr(payment.order, 'invoice', None), 'number', ''),
            customer_label(payment), payment.method_name, payment.reference, payment.order.currency,
            payment.amount, payment.cash_received, payment.change_given, payment.verification_label,
        )] for payment in filtered[:MAX_EXPORT_ROWS].iterator(chunk_size=500))
        return stream_csv("versabill-payments.csv", ['Payment ID','Recorded (IST)','Outlet','Order','Invoice','Customer','Method','Reference','Currency','Amount','Cash received','Change','Verification'], rows)
    totals = summary(base)
    count = sum(r['transactions'] for r in totals)
    mix = list(base.order_by().values('order__currency','method_category','method_name').annotate(amount=Sum('amount'), transactions=Count('pk')).order_by('order__currency','-amount','method_name'))
    comparison = []
    if request.workspace_organisation_scope:
        outlets = [{'pk': row.pk, 'name': row.name} for row in request.workspace_outlets]
        if len(outlets) > 1:
            rows = list(base.order_by().values('order__outlet_id','order__currency').annotate(amount=Sum('amount'), transactions=Count('pk'), orders=Count('order_id',distinct=True)))
            index = {(r['order__outlet_id'],r['order__currency']):r for r in rows}
            for t in totals or [{'order__currency':''}]:
                currency = t['order__currency']
                maximum = max((r['amount'] for r in rows if r['order__currency'] == currency),default=ZERO)
                comparison.append({'currency':currency,'outlets':[dict(index.get((o['pk'],currency),{'amount':ZERO,'transactions':0,'orders':0}),name=o['name']) for o in outlets]})
                for r in comparison[-1]['outlets']:
                    r['percent'] = round(r['amount'] / maximum * 100,2) if maximum else ZERO
    by_currency = {t['order__currency']:t['amount'] for t in totals}
    for r in mix:
        r['percent'] = round(r['amount']/by_currency[r['order__currency']]*100,2) if by_currency[r['order__currency']] else ZERO
    paginator = Paginator(filtered, 25)
    if not method and not q:
        paginator.count = count
    page = paginator.get_page(request.GET.get('page'))
    page.object_list = [decorate(p) for p in page.object_list]
    detail = None
    key = request.GET.get('payment','')
    if key:
        if key.isascii() and key.isdigit() and len(key)<=18:
            detail = scope.select_related('order','order__outlet','order__invoice').filter(pk=key).first()
        if detail:
            decorate(detail)
            if detail.confirmation_id:
                detail.refunds = list(detail.confirmation.refunds.order_by("-received_at", "-pk"))
        else:
            error = 'Payment not available in this workspace.'
    params = request.GET.copy()
    for k in ('page','payment','export'):
        params.pop(k,None)
    pending = ()
    if can_export:
        outlets = request.workspace_outlets if request.workspace_organisation_scope else [request.workspace_outlet.pk]
        pending = PaymentConfirmation.objects.filter(
            organisation=request.workspace_organisation, outlet_id__in=outlets,
            order_payment__isnull=True,
        ).select_related("outlet").annotate(refunded=Sum("refunds__amount", default=ZERO)).order_by("-received_at", "-pk")[:25]
    return render(request,'main/payments.html',dict(page_name='payments',page=page,totals=totals,count=count,mix=mix,comparison=comparison,q=q,start=start,end=end,method=method,methods=methods,detail=detail,error=error,can_export=can_export,filters=params.urlencode(),pending_settlements=pending))
