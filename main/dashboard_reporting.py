"""Read-only dashboard aggregates. All data is scoped by the workspace decorator."""
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, Exists, OuterRef, Prefetch, Sum, Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_safe
from django.views.decorators.cache import never_cache

from .access_control import workspace_required, has_permission
from .models import (OrderMaster, OrderItemMaster, KitchenTicketMaster, OutletMaster,
                     UserOutletAssignmentMaster, DiningTableMaster)
from .reporting_queries import completed_day, payment_activity
from .services.order_numbering import display_number

TZ = ZoneInfo('Asia/Kolkata')
ZERO = Decimal('0')
SYMBOLS = {'INR': '₹', 'USD': '$', 'EUR': '€', 'GBP': '£'}


def money(value, currency):
    return f'{SYMBOLS.get(currency, currency + " ")}{value or ZERO:,.2f}'


def dashboard_totals(paid, today, yesterday, elapsed, start, now, days, org):
    """Scan the two adjacent ranges once, keeping the original half-open windows."""
    span = timedelta(days=days)
    current = Q(completed_at__gte=today)
    previous = Q(completed_at__gte=yesterday, completed_at__lt=yesterday + elapsed)
    selected = Q(completed_at__gte=start)
    customer = Q(customer__organisation=org)
    row = period(paid, start - span, now).aggregate(
        sales=Sum("total", filter=current), orders=Count("pk", filter=current),
        old_sales=Sum("total", filter=previous), old_orders=Count("pk", filter=previous),
        range_sales=Sum("total", filter=selected),
        previous_sales=Sum("total", filter=Q(completed_at__lt=now - span)),
        customers=Count("customer_id", distinct=True, filter=selected & customer),
        today_customers=Count("customer_id", distinct=True, filter=current & customer),
        walkins=Count("pk", filter=selected & Q(customer__isnull=True)),
    )
    for field in ("sales", "old_sales", "range_sales", "previous_sales"):
        row[field] = row[field] or ZERO
    for prefix in ("", "old_"):
        count = row[prefix + "orders"]
        row[prefix + "average"] = row[prefix + "sales"] / count if count else ZERO
    return row


def change(current, previous):
    if not previous:
        return 'No prior activity' if current else 'No change'
    return f'{(current - previous) / previous * 100:+.1f}%'


def period(qs, start, end):
    return qs.filter(completed_at__gte=start, completed_at__lt=end)


def midnight(day):
    return datetime.combine(day, time.min, tzinfo=TZ)


def daily_trend(qs, dates):
    if not dates:
        return []
    day_field = completed_day(qs, dates[0], TZ)
    if day_field is not None:
        grouped = qs.order_by().annotate(day=day_field).values('day').annotate(
            sales=Sum('total'), orders=Count('pk'))
        by_day = {row['day']: row for row in grouped}
        return [{'label': day.strftime('%d %b'), 'sales': float(by_day.get(day, {}).get('sales', ZERO)),
                 'orders': by_day.get(day, {}).get('orders', 0)} for day in dates]

    expressions = {}
    for i, day in enumerate(dates):
        bounds = Q(completed_at__gte=midnight(day),
                   completed_at__lt=midnight(day + timedelta(days=1)))
        expressions[f'sales_{i}'] = Sum('total', filter=bounds)
        expressions[f'orders_{i}'] = Count('pk', filter=bounds)
    result = qs.aggregate(**expressions)
    return [
        {'label': day.strftime('%d %b'),
         'sales': float(result[f'sales_{i}'] or ZERO),
         'orders': result[f'orders_{i}']}
        for i, day in enumerate(dates)
    ]


def status_of(order):
    if order.status == 'cancelled':
        return 'Cancelled', 'danger'
    states = {t.status for t in order.kitchen_tickets.all()}
    for state, label, style in [('new', 'New', 'info'), ('preparing', 'Preparing', 'warning'),
                                ('ready', 'Ready', 'success'), ('served', 'Served', 'success')]:
        if state in states:
            return label, style
    return order.get_status_display(), 'success' if order.status == 'completed' else 'warning'


@never_cache
@workspace_required(permission='dashboard.view', allow_organisation_scope=True)
@require_safe
def dashboard(request):
    member = request.workspace_membership
    org = request.workspace_organisation
    # Never use query string outlet IDs. Only the validated workspace may select scope.
    all_outlets = request.workspace_organisation_scope and member.role.code == 'owner'
    outlets = list(request.workspace_outlets if all_outlets else [request.workspace_outlet])
    ids = [o.pk for o in outlets]
    base = OrderMaster.objects.filter(organisation=org, outlet_id__in=ids)
    paid = base.filter(status=OrderMaster.Status.COMPLETED, completed_at__isnull=False)
    currencies = list(paid.order_by().values_list('currency', flat=True).distinct())
    if not currencies:
        settings = OutletMaster.objects.filter(organisation=org, pk__in=ids).order_by().values_list(
            'store_settings__currency', flat=True,
        ).distinct()
        currencies = {value or 'INR' for value in settings} or {'INR'}
    currencies = sorted(currencies)
    currency = request.GET.get('currency', '')
    if currency not in currencies:
        currency = 'INR' if 'INR' in currencies else currencies[0]
    paid = paid.filter(currency=currency)
    days = int(request.GET.get('days', '7')) if request.GET.get('days') in ('7','30','90') else 7
    now = timezone.now()
    today = now.astimezone(TZ).date()
    start = midnight(today - timedelta(days=days-1))
    today_start = midnight(today)
    elapsed = now - today_start
    current = period(paid, today_start, now)
    yesterday = today_start - timedelta(days=1)
    selected = period(paid, start, now)
    totals = dashboard_totals(paid, today_start, yesterday, elapsed, start, now, days, org)
    dates = [today - timedelta(days=days - 1 - i) for i in range(days)]
    trend = daily_trend(selected, dates)
    # Aggregate each relation independently: joining payments and lines would multiply sales.
    payments = sorted(payment_activity(selected, 'method_name'), key=lambda row: (-row['collected'], row['method_name']))
    for payment in payments:
        payment['amount'] = payment['collected']
    collected = sum((p['amount'] for p in payments), ZERO)
    palette = ['#315b49','#d9f477','#88ab8f','#8faad0','#d8af67','#9682b6','#b76c65','#657d73']
    for index, p in enumerate(payments):
        p['color'] = palette[index % len(palette)]
        p['display'] = money(p['amount'], currency)
        p['share'] = round(float(p['amount']/collected*100), 1) if collected else 0
    channel_counts = dict(current.values('mode').annotate(n=Count('pk')).values_list('mode','n'))
    channels = [{'label': label, 'count': channel_counts.get(code,0), 'share': round(channel_counts.get(code,0)*100/totals['orders'],1) if totals['orders'] else 0, 'icon': icon}
                for code,label,icon in [('walk_in','Walk-in','shop'),('dine_in','Dine in','cup-hot'),('takeaway','Takeaway','bag'),('delivery','Delivery','bicycle')]]
    top = list(OrderItemMaster.objects.filter(order__in=current).values('item_id','item_name','stock_unit').annotate(qty=Sum('quantity'), sales=Sum('total')).order_by('-sales','item_id')[:5])
    for item in top:
        item['display'] = money(item['sales'], currency)
    can_staff = member.role.code == 'owner' or has_permission(member, 'staff.manage')
    assignments = UserOutletAssignmentMaster.objects.filter(outlet_id__in=ids, membership__organisation=org, membership__is_active=True, membership__user__is_active=True, is_active=True)
    staff_by = dict(assignments.values('outlet_id').annotate(n=Count('membership__user_id',distinct=True)).values_list('outlet_id','n')) if can_staff else {}
    customer_count = totals['customers']
    repeated = selected.filter(customer__organisation=org).values('customer_id').annotate(n=Count('pk')).filter(n__gte=2).count()
    walkins = totals['walkins']
    outlet_sales = {r['outlet_id']:r for r in selected.values('outlet_id').annotate(sales=Sum('total'), orders=Count('pk'), customers=Count('customer_id', filter=Q(customer__organisation=org), distinct=True))}
    comparison = []
    max_sales = max((r['sales'] for r in outlet_sales.values()), default=ZERO)
    for o in outlets:
        r = outlet_sales.get(o.pk, {'sales':ZERO,'orders':0,'customers':0})
        comparison.append({'name':o.name, 'sales':money(r['sales'],currency), 'orders':r['orders'], 'customers':r['customers'], 'staff':staff_by.get(o.pk,0), 'share':round(float(r['sales']/max_sales*100),1) if max_sales else 0, 'average':money(r['sales']/r['orders'] if r['orders'] else ZERO,currency)})
    comparison.sort(key=lambda r: r['share'], reverse=True)
    max_staff = max((r['staff'] for r in comparison), default=0)
    max_customers = max((r['customers'] for r in comparison), default=0)
    for r in comparison:
        r['staff_share'] = 100*r['staff']/max_staff if max_staff else 0
        r['customer_share'] = 100*r['customers']/max_customers if max_customers else 0
    tables = DiningTableMaster.objects.filter(outlet_id__in=ids,is_active=True)
    table_total = tables.count()
    unfinished_kitchen = KitchenTicketMaster.objects.filter(order_id=OuterRef('pk'),
                                                            status__in=['new', 'preparing', 'ready'])
    running = base.filter(
        Q(status__in=['draft', 'held']) | (Q(status='completed') & Exists(unfinished_kitchen))
    )
    running_summary = running.aggregate(
        orders=Count('pk'), occupied=Count('dining_table_id', distinct=True, filter=Q(dining_table__in=tables)),
    )
    occupied = running_summary['occupied']
    preparing = base.exclude(status='cancelled').filter(kitchen_tickets__status__in=['new','preparing']).distinct().count()
    ready = base.exclude(status='cancelled').filter(kitchen_tickets__status='ready').exclude(pk__in=base.filter(kitchen_tickets__status__in=['new','preparing']).values('pk')).distinct().count()
    # No customer PII is rendered without customer permission. No order list without order permission.
    can_orders = has_permission(member,'orders.view')
    can_customers = member.role.code == 'owner' or has_permission(member,'customers.view')
    def rows(qs, limit):
        if not can_orders:
            return []
        result=[]
        orders = qs.select_related('outlet', 'customer', 'dining_table').only(
            'order_number', 'outlet__name', 'customer__organisation_id', 'customer__name',
            'dining_table__outlet_id', 'dining_table__name', 'mode', 'status', 'created_at', 'total', 'currency',
        ).prefetch_related(Prefetch(
            'kitchen_tickets', queryset=KitchenTicketMaster.objects.only('order_id', 'status'),
        ))
        for o in orders.order_by('-created_at', '-pk')[:limit]:
            label, style = status_of(o)
            result.append({'number':display_number(o),'outlet':o.outlet.name,'time':o.created_at.astimezone(TZ).strftime('%d %b, %I:%M %p'),'customer':(o.customer.name or 'Registered customer') if can_customers and o.customer_id and o.customer.organisation_id==org.pk else 'Walk-in' if not o.customer_id else 'Registered customer','mode':o.dining_table.name if o.dining_table_id and o.dining_table.outlet_id==o.outlet_id else o.get_mode_display(),'status':label,'style':style,'payment':o.get_status_display(),'total':money(o.total,o.currency)})
        return result
    unique_staff = 0
    if can_staff:
        unique_staff = (assignments.values('membership__user_id').distinct().count()
                        if all_outlets else staff_by.get(ids[0], 0))
    cards = [{'label':"Today's sales",'value':money(totals['sales'],currency),'change':change(totals['sales'],totals['old_sales']),'icon':'currency-rupee','tone':'mint'}, {'label':'Paid orders today','value':totals['orders'],'change':change(totals['orders'],totals['old_orders']),'icon':'bag-check','tone':'blue'}, {'label':'Average order value','value':money(totals['average'],currency),'change':change(totals['average'],totals['old_average']),'icon':'graph-up-arrow','tone':'amber'}]
    cards.append({'label':'Active outlets' if all_outlets else 'Table occupancy' if table_total else 'Customers today','value':len(outlets) if all_outlets else f'{occupied*100/table_total:.0f}%' if table_total else totals['today_customers'],'change':'Current workspace','icon':'buildings' if all_outlets else 'people','tone':'violet'})
    return render(request,'main/dashboard.html',{
        'page_name':'dashboard','dashboard_all':all_outlets,'dashboard_scope':org.name if all_outlets else outlets[0].name,
        'cards':cards,'days':days,'currencies':currencies,'currency':currency,'range_total':money(totals['range_sales'],currency), 'range_change':change(totals['range_sales'],totals['previous_sales']), 'trend':trend,'payment_chart':{'labels':[p['method_name'] for p in payments],'values':[float(p['amount']) for p in payments]},'payments':payments,'collected':money(collected,currency),'channels':channels,'top_items':top,'comparison':comparison,'can_staff':can_staff,'unique_staff':unique_staff,'customer_count':customer_count,'repeated':repeated,'walkins':walkins,'table_total':table_total,'occupied':occupied,'available':table_total-occupied,'running_count':running_summary['orders'],'preparing':preparing,'ready':ready,'recent':rows(base,8),'live':rows(running,4),'dashboard_can_orders':can_orders,'dashboard_can_customers':can_customers,'as_of':now.astimezone(TZ).strftime('%d %b, %I:%M %p IST'),
    })
