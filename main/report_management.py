"""Workspace-scoped, read-only business reports."""
from math import ceil
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, Sum, Q, F
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from .csv_exports import bounded_csv_export, stream_csv
from .access_control import workspace_required
from .models import OrderMaster, KitchenTicketMaster
from .reporting_queries import completed_day, payment_activity

TZ = ZoneInfo('Asia/Kolkata')
ZERO = Decimal('0.00')


def midnight(day):
    return datetime.combine(day, time.min, TZ)


def report_scope(request):
    ids = (request.workspace_outlets.values_list('pk', flat=True)
           if request.workspace_organisation_scope else [request.workspace_outlet.pk])
    return OrderMaster.objects.filter(organisation=request.workspace_organisation,
                                      outlet_id__in=ids)


MONEY_FIELDS = ('billed', 'discounts', 'gst', 'cess')


def order_financials(qs, *group):
    return qs.order_by().values(*group).annotate(
        billed=Sum('total'), discounts=Sum('discount'), gst=Sum('gst_amount'),
        cess=Sum('cess_amount'), orders=Count('pk'))


def financial_rows(rows, *group):
    grouped = {}
    for row in rows:
        key = tuple(row[field] for field in group)
        total = grouped.setdefault(key, dict(zip(group, key), orders=0, **dict.fromkeys(MONEY_FIELDS, ZERO)))
        for field in MONEY_FIELDS:
            total[field] += row[field] or ZERO
        total['orders'] += row['orders']
    for total in grouped.values():
        total['net'] = total['billed'] - total['gst'] - total['cess']
        total['average'] = total['billed'] / total['orders']
    return list(grouped.values())


def daily_trend(qs, first, last, currencies):
    if not currencies:
        return []
    days = [first + timedelta(days=i) for i in range((last-first).days+1)]
    day_field = completed_day(qs, first, TZ)
    if day_field is not None:
        grouped = qs.order_by().annotate(day=day_field).values_list('currency', 'day').annotate(total=Sum('total'))
        values = {(currency, day): total for currency, day, total in grouped}
    else:
        values = {}
        for offset in range(0, len(days), 31):
            chunk = days[offset:offset+31]
            expressions = {
                f'day_{i}': Sum('total', filter=Q(
                    completed_at__gte=midnight(day), completed_at__lt=midnight(day+timedelta(days=1))))
                for i, day in enumerate(chunk)
            }
            for row in qs.order_by().values('currency').annotate(**expressions):
                values.update({(row['currency'], day): row[f'day_{i}'] for i, day in enumerate(chunk)})
    result = []
    for currency in currencies:
        points = [{'label': day.strftime('%d %b'), 'value': values.get((currency, day)) or ZERO} for day in days]
        maximum = max((p['value'] for p in points), default=ZERO)
        for p in points:
            p['width'] = int(p['value']*100/maximum) if maximum else 0
        result.append({'currency': currency, 'points': points})
    return result


def percentage_change(current, previous):
    if previous == 0:
        return None
    return round((current - previous) * 100 / previous, 1)


def chart_series(trend):
    """Group long periods into at most six bars, retaining every daily value."""
    result = []
    for series in trend:
        points = series['points']
        size = max(1, ceil(len(points) / 6))
        buckets = [points[i:i + size] for i in range(0, len(points), size)]
        result.append({
            'currency': series['currency'],
            'labels': [b[0]['label'] if len(b) == 1 else
                       b[0]['label'] + ' – ' + b[-1]['label'] for b in buckets],
            'values': [str(sum((p['value'] for p in b), ZERO)) for b in buckets],
        })
    return result


def safe_csv(value):
    s = str(value)
    return "'"+s if s.lstrip().startswith(('=', '+', '-', '@')) or s.startswith(('\t','\r','\n')) else s


@never_cache
@workspace_required(permission='reports.view', allow_organisation_scope=True)
@require_GET
@bounded_csv_export
def reports(request):
    today = datetime.now(TZ).date()
    start = request.GET.get('start', (today-timedelta(days=29)).isoformat())
    end = request.GET.get('end', today.isoformat())
    error = ''
    scope = report_scope(request)
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first > last or (last-first).days > 365:
            raise ValueError
        lower, upper = midnight(first), midnight(last+timedelta(days=1))
        base = scope.filter(status=OrderMaster.Status.COMPLETED, completed_at__gte=lower, completed_at__lt=upper)
    except (ValueError, OverflowError):
        error = 'Choose a valid date range of at most 366 days.'
        first = last = today
        base = scope.none()
    can_export = request.workspace_membership.role.code in ('owner', 'admin')
    if request.GET.get('export') == '1':
        if not can_export:
            return HttpResponse('Export requires owner or administrator access.', status=403)
        if error:
            return HttpResponse(error, status=400)
        group = ('outlet__name', 'currency')
        finances = financial_rows(order_financials(base, *group), *group)
        tenders = {(p['order__outlet__name'], p['order__currency']): p
                   for p in payment_activity(base, 'order__outlet__name', 'order__currency')}
        def export_row(row):
            tender = tenders.get((row['outlet__name'], row['currency']), {})
            return [safe_csv(value) for value in (
                start, end, row['outlet__name'], row['currency'], row['orders'], row['billed'],
                row['net'], row['discounts'], row['gst'], row['cess'], round(row['average'], 2),
                tender.get('refunded', ZERO), tender.get('collected', ZERO),
            )]
        rows = (export_row(row) for row in finances)
        return stream_csv(
            "versabill-sales-report.csv",
            ['Period start','Period end','Outlet','Currency','Completed orders','Billed','Sales excluding tax','Discounts','GST','Cess','Average order','Provider refunds','Collections after refunds'],
            rows,
        )
    fields = ('currency', 'mode', 'outlet_id') if request.workspace_organisation_scope else ('currency', 'mode')
    current_rows = list(order_financials(base, *fields))
    totals = sorted(financial_rows(current_rows, 'currency'), key=lambda r:r['currency'])
    previous = {}
    previous_count = 0
    if not error:
        try:
            previous_lower = midnight(first - timedelta(days=(last-first).days+1))
            previous_base = scope.filter(status=OrderMaster.Status.COMPLETED,
                                         completed_at__gte=previous_lower,
                                         completed_at__lt=lower)
            previous = {r['currency']: r for r in financial_rows(order_financials(previous_base, 'currency'), 'currency')}
            previous_count = sum(r['orders'] for r in previous.values())
        except (ValueError, OverflowError):
            pass
    for row in totals:
        prior = previous.get(row['currency'], {})
        for key in ('billed', 'net', 'average'):
            row[key + '_change'] = percentage_change(row[key], prior.get(key, ZERO))
        row['tax'] = row['gst'] + row['cess']
    currencies = [r['currency'] for r in totals]
    count = sum(r['orders'] for r in totals)
    channels = financial_rows(current_rows, 'currency', 'mode')
    mode_labels = dict(OrderMaster.Mode.choices)
    total_map = {r['currency']:r['billed'] for r in totals}
    for row in channels:
        row['label'] = mode_labels.get(row['mode'], row['mode'])
        denominator = total_map[row['currency']]
        row['share'] = int(row['billed']*100/denominator) if denominator else 0
    categories = list(base.filter(lines__isnull=False).order_by().values(
        order__currency=F('currency'), item__category__name=F('lines__item__category__name'),
    ).annotate(line_billed=Sum('lines__total'), line_gst=Sum('lines__gst_amount'), line_cess=Sum('lines__cess_amount')))
    for row in categories:
        row['net'] = (row['line_billed'] or ZERO)-(row['line_gst'] or ZERO)-(row['line_cess'] or ZERO)
    categories.sort(key=lambda r:(r['order__currency'], -r['net']))
    top = []
    for currency in currencies:
        top.extend([r for r in categories if r['order__currency']==currency][:5])
    tenders = {p['order__currency']: p for p in payment_activity(base, 'order__currency')}
    for row in totals:
        tender = tenders.get(row['currency'], {})
        row['refunded'] = tender.get('refunded', ZERO)
        row['collected'] = tender.get('collected', ZERO)
    comparison = []
    if request.workspace_organisation_scope:
        outlets = list(request.workspace_outlets.order_by('name','pk').values('pk','name'))
        if len(outlets)>1:
            grouped = {(r['outlet_id'],r['currency']):r for r in financial_rows(current_rows, 'outlet_id', 'currency')}
            for currency in currencies or ['']:
                rows = []
                for outlet in outlets:
                    row = grouped.get((outlet['pk'],currency), {'billed':ZERO,'net':ZERO,'orders':0,'average':ZERO,'gst':ZERO,'cess':ZERO,'discounts':ZERO})
                    rows.append(dict(row, name=outlet['name'], currency=currency))
                maximum = max(r['billed'] for r in rows)
                for row in rows:
                    row['width'] = int(row['billed']*100/maximum) if maximum else 0
                comparison.extend(rows)
    prep_total = None
    prep_count = 0
    if not error:
        tickets = KitchenTicketMaster.objects.filter(order__in=scope, started_at__isnull=False,
            ready_at__gte=lower, ready_at__lt=upper).exclude(order__status=OrderMaster.Status.CANCELLED)
        timing = tickets.filter(ready_at__gte=F('started_at')).aggregate(
            duration=Sum(F('ready_at') - F('started_at')), tickets=Count('pk'))
        prep_total = timing['duration']
        prep_count = timing['tickets']
        cohort = scope.filter(created_at__gte=lower, created_at__lt=upper).aggregate(
            placed=Count('pk'), finished=Count('pk',filter=Q(status=OrderMaster.Status.COMPLETED)))
    else:
        cohort = {'placed':0,'finished':0}
    completion = round(100*cohort['finished']/cohort['placed'],1) if cohort['placed'] else None
    trend = daily_trend(base,first,last,currencies)
    return render(request,'main/reports.html',dict(page_name='reports', start=start,end=end,error=error,
        totals=totals,count=count,channels=channels,categories=top,comparison=comparison,
        trend=trend, chart_data=chart_series(trend), first=first, last=last,
        order_change=percentage_change(count, previous_count) if not error else None,
        can_export=can_export,prep_count=prep_count,
        prep_minutes=round(Decimal(prep_total // timedelta(microseconds=1)) / prep_count / 60000000, 1) if prep_total is not None else None,
        completion=completion,cohort=cohort))
