"""Outlet-scoped restaurant operations using existing workspace permissions."""
from datetime import datetime, time, timedelta
from hashlib import sha256
from json import dumps
from urllib.parse import urlencode

from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Exists, Max, OuterRef, Prefetch, Q, Subquery, Value, When
from django.http import HttpResponse, HttpResponseNotModified, JsonResponse, HttpResponseBadRequest
from django.middleware.csrf import get_token
from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_etags
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.contrib import messages
from . import pos_activity as activity
from .access_control import workspace_required, has_permission
from .models import DiningTableMaster, KitchenTicketItemMaster, KitchenTicketMaster, OrderMaster, OutletMaster
from .services.restaurant import active_orders
from .services.order_numbering import display_number


def scoped(request):
    return OrderMaster.objects.filter(organisation=request.workspace_organisation,outlet=request.workspace_outlet)


def table_rows(request):
    orders = active_orders(scoped(request)).filter(dining_table__isnull=False).order_by('pk')
    occupied = {o.dining_table_id:o for o in orders}
    return [{'id':t.pk,'name':t.name,'floor':t.floor,'capacity':t.capacity,'order':occupied.get(t.pk),'order_id':str(occupied[t.pk].public_id) if t.pk in occupied else '', 'status': 'occupied' if t.pk in occupied else 'available'} for t in DiningTableMaster.objects.filter(outlet=request.workspace_outlet,is_active=True).order_by('floor','name')]

@workspace_required(permission='pos.use',require_outlet=True)
@require_GET
def table_picker(request):
    if str(request.GET.get('outlet_id'))!=str(request.workspace_outlet.pk):
        return JsonResponse({'ok':False,'error':'Outlet changed. Reload POS.'},status=409)
    rows=table_rows(request)
    can_handover = has_permission(request.workspace_membership, "orders.edit")
    for row in rows:
        order = row.pop("order")
        row["paid"] = bool(order and order.status == OrderMaster.Status.COMPLETED)
        if order and order.created_by_id != request.user.pk and not can_handover:
            row["order_id"] = ""
    return JsonResponse({"ok": True, "tables": rows})

@workspace_required(permission='orders.view',require_outlet=True)
@require_GET
def tables(request):
    rows=table_rows(request)
    floors=sorted({t['floor'] for t in rows})
    floor=request.GET.get('floor','')
    return render(request,'main/tables.html',{'page_name':'tables','tables':[t for t in rows if not floor or t['floor']==floor],'floors':floors,'floor':floor,'total':len(rows),'occupied':sum(t['status']=='occupied' for t in rows),'available':sum(t['status']=='available' for t in rows),'can_manage':has_permission(request.workspace_membership,'tables.manage')})

@workspace_required(permission='tables.manage',require_outlet=True)
@require_POST
@transaction.atomic
def table_save(request):
    if request.POST.get('outlet_id')!=str(request.workspace_outlet.pk): return HttpResponseBadRequest('Outlet changed.')
    OutletMaster.objects.select_for_update().get(pk=request.workspace_outlet.pk)
    name=request.POST.get('name','').strip(); floor=request.POST.get('floor','').strip() or 'Ground floor'
    try: capacity=int(request.POST.get('capacity',''))
    except ValueError: return HttpResponseBadRequest('Invalid capacity.')
    if not name or len(name)>60 or len(floor)>60 or not 1<=capacity<=100: return HttpResponseBadRequest('Invalid table details.')
    pk=request.POST.get('id')
    qs=DiningTableMaster.objects.filter(outlet=request.workspace_outlet)
    table=get_object_or_404(qs,pk=pk) if pk else DiningTableMaster(outlet=request.workspace_outlet)
    if qs.filter(name__iexact=name).exclude(pk=table.pk).exists(): return HttpResponseBadRequest('Table name already exists.')
    if table.pk and active_orders(table.orders.all()).exists(): return HttpResponseBadRequest('Finish the running order before editing this table.')
    table.name=name; table.floor=floor; table.capacity=capacity; table.save()
    return redirect('main:tables')

KITCHEN_PAGE_SIZE = 20
KITCHEN_STAGES = (
    ('new', 'New', 'Start'),
    ('preparing', 'Preparing', 'Mark ready'),
    ('ready', 'Ready', 'Serve'),
)
KITCHEN_TRANSITIONS = {
    'new': ('preparing', 'started_at'),
    'preparing': ('ready', 'ready_at'),
    'ready': ('served', 'served_at'),
}


def kitchen_url(stage, page=1):
    params = {'stage': stage}
    if page != 1:
        params['page'] = page
    return f"{reverse('main:kitchen')}?{urlencode(params)}"


@never_cache
@workspace_required(permission='kitchen.view', require_outlet=True)
@require_GET
def kitchen(request):
    fragment = request.GET.get('fragment') == 'queue'
    outlet = request.workspace_outlet
    if fragment and request.GET.get('outlet') != str(outlet.pk):
        return HttpResponse(status=409)

    tickets = KitchenTicketMaster.objects.filter(
        order__in=scoped(request).exclude(status=OrderMaster.Status.CANCELLED),
        status__in=KITCHEN_TRANSITIONS,
    )
    # Include arrivals outside the displayed stage/page in the existing count query.
    groups = tickets.values('status').annotate(total=Count('pk'), latest=Max('pk'))
    # A batch may contain several KOTs. Count only this outlet's arrivals, never
    # infer the number from gaps in globally allocated IDs.
    after = request.GET.get('after', '')
    if fragment and after.isascii() and after.isdecimal() and len(after) <= 19 and int(after) < 2**63:
        groups = groups.annotate(arrivals=Count('pk', filter=Q(pk__gt=int(after))))
    counts = {group['status']: group['total'] for group in groups}
    latest_ticket = max((group['latest'] for group in groups), default=0)
    stage = request.GET.get('stage')
    if stage not in KITCHEN_TRANSITIONS:
        stage = next((key for key, _, _ in KITCHEN_STAGES if counts.get(key)), 'new')

    total = counts.get(stage, 0)
    pages = max(1, (total + KITCHEN_PAGE_SIZE - 1) // KITCHEN_PAGE_SIZE)
    raw_page = request.GET.get('page', '1')
    page = int(raw_page) if raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 9 else 1
    page = min(max(page, 1), pages)
    offset = (page - 1) * KITCHEN_PAGE_SIZE
    rows = []
    if total:
        rows = list(tickets.filter(status=stage).select_related('order__dining_table').only(
            'number', 'note', 'created_at', 'order__order_number', 'order__mode', 'order__dining_table__name',
        ).prefetch_related(Prefetch(
            'items',
            queryset=KitchenTicketItemMaster.objects.only('ticket_id', 'item_name', 'quantity').order_by('pk'),
        )).order_by('created_at', 'pk')[offset:offset + KITCHEN_PAGE_SIZE])
        for ticket in rows:
            ticket.label = display_number(ticket.order)

    summary = [
        {'key': key, 'label': label, 'count': counts.get(key, 0), 'url': kitchen_url(key)}
        for key, label, _ in KITCHEN_STAGES
    ]
    context = {
        'page_name': 'kitchen', 'outlet': outlet, 'stages': summary, 'stage': stage,
        'latest_ticket': str(latest_ticket),
        'tickets': rows, 'action': next(action for key, _, action in KITCHEN_STAGES if key == stage),
        'can_manage': has_permission(request.workspace_membership, 'kitchen.update'),
        'page': page, 'pages': pages, 'queue_url': kitchen_url(stage, page),
        'previous_url': kitchen_url(stage, page - 1) if page > 1 else '',
        'next_url': kitchen_url(stage, page + 1) if page < pages else '',
    }
    # Build a stable validator from everything rendered by this queue, excluding
    # the one-time masking of the CSRF token.
    rendered_tickets = [
        (ticket.pk, ticket.number, ticket.label, ticket.note, ticket.created_at,
         ticket.order.mode, ticket.order.dining_table.name if ticket.order.dining_table else "",
         [(item.item_name, item.quantity) for item in ticket.items.all()])
        for ticket in rows
    ]
    version = dumps((outlet.pk, stage, page, pages, counts, latest_ticket, context["can_manage"], rendered_tickets),
                    sort_keys=True, default=str)
    queue_tag = f'"{sha256(version.encode()).hexdigest()}"'
    context["queue_tag"] = queue_tag
    if fragment:
        # Response compression marks the tag as weak (W/), so compare the value only.
        if queue_tag in [tag.removeprefix("W/") for tag in parse_etags(request.headers.get("If-None-Match", ""))]:
            response = HttpResponseNotModified()
        else:
            context['csrf_token'] = get_token(request)
            response = HttpResponse(get_template('main/kitchen.html#queue').render(context))
            response["X-Kitchen-Arrivals"] = str(sum(group.get('arrivals', 0) for group in groups))
        response["ETag"] = queue_tag
        return response
    return render(request, 'main/kitchen.html', context)


@never_cache
@workspace_required(permission='kitchen.update', require_outlet=True)
@require_POST
@transaction.atomic
def advance(request, pk):
    if request.POST.get('outlet_id') != str(request.workspace_outlet.pk):
        return HttpResponseBadRequest('Outlet changed.')
    expected = request.POST.get('expected')
    transition = KITCHEN_TRANSITIONS.get(expected)
    if transition is None:
        return HttpResponseBadRequest('Invalid ticket status.')

    OutletMaster.objects.select_for_update().get(pk=request.workspace_outlet.pk)
    ticket = get_object_or_404(
        KitchenTicketMaster.objects.select_for_update().select_related('order').defer(
            'order__customer_snapshot', 'order__seller_snapshot', 'order__note', 'order__delivery_address',
        ),
        pk=pk, order__in=scoped(request).exclude(status=OrderMaster.Status.CANCELLED),
    )
    updated = ticket.status == expected
    if updated:
        ticket.status, field = transition
        setattr(ticket, field, timezone.now())
        ticket.save(update_fields=['status', field])
        activity.kitchen_event(ticket.order, request.user, ticket, ticket.status,
                               getattr(ticket, field)).save(force_insert=True)

    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({'ok': updated}, status=200 if updated else 409)
    if not updated:
        messages.warning(request, 'This ticket has already moved. The queue is up to date.')
    page = request.POST.get('page', '1')
    return redirect(kitchen_url(expected, page if page.isascii() and page.isdecimal() and len(page) <= 9 else 1))


@workspace_required(permission='kitchen.view',require_outlet=True)
@require_GET
def kot_print(request,pk):
    from .pos_invoices import print_settings
    ticket = get_object_or_404(
        KitchenTicketMaster.objects.select_related('order__outlet', 'order__dining_table'),
        pk=pk, order__in=scoped(request),
    )
    activity.event(ticket.order, request.user, activity.Kind.KOT_VIEW,
                   details={"ticket": ticket.number}).save(force_insert=True)
    return render(request, 'main/kot_print.html', {
        'ticket': ticket, 'number': display_number(ticket.order), 'settings': print_settings(ticket.order),
    })

ORDER_PAGE_SIZE = 25
KITCHEN_STATES = tuple(KitchenTicketMaster._meta.get_field('status').choices)
ORDER_STATUSES = (*OrderMaster.Status.choices, *KITCHEN_STATES)


def order_filters(request):
    search = request.GET.get('q', '').strip()[:100]
    status = request.GET.get('status', '')
    return search, status if status in dict(ORDER_STATUSES) else ''


def order_query(request):
    search, status = order_filters(request)
    params = {key: value for key, value in (('q', search), ('status', status)) if value}
    cursor = request.GET.get('cursor', '')
    page = request.GET.get('page', '')
    if cursor and len(cursor) <= 512:
        params['cursor'] = cursor
    elif page.isascii() and page.isdecimal() and len(page) <= 9:
        params['page'] = page
    return params


def order_pagination(qs, params, scope):
    salt = f'minty.orders:{scope}:{params.get("q", "")}:{params.get("status", "")}'
    query = {key: value for key, value in params.items() if key not in ('page', 'cursor')}
    cursor = params.get('cursor')
    if 'page' in params:
        # Keep existing bookmarks working. New navigation uses bounded slices.
        ordered = qs.order_by('-created_at', '-pk')
        page = Paginator(ordered.values_list('pk', flat=True), ORDER_PAGE_SIZE).get_page(params['page'])
        rows = list(ordered.filter(pk__in=list(page)))
        has_previous, has_next = page.has_previous(), page.has_next()
    else:
        before = False
        try:
            direction, raw_time, pk = signing.loads(cursor, salt=salt) if cursor else (None, None, None)
        except signing.BadSignature:
            direction = raw_time = pk = None
        if direction:
            boundary = parse_datetime(raw_time)
            before = direction == 'before'
            op = 'gt' if before else 'lt'
            window = qs.filter(Q(**{f'created_at__{op}': boundary}) | Q(created_at=boundary, **{f'pk__{op}': pk}))
        else:
            window = qs
        ordered = ('created_at', 'pk') if before else ('-created_at', '-pk')
        rows = list(window.order_by(*ordered)[:ORDER_PAGE_SIZE + 1])
        more = len(rows) > ORDER_PAGE_SIZE
        rows = rows[:ORDER_PAGE_SIZE]
        if before:
            rows.reverse()
        if not rows and direction:
            return order_pagination(qs, query, scope)
        has_previous, has_next = (more, True) if before else (bool(direction), more)

    def link(direction, order):
        token = signing.dumps([direction, order.created_at.isoformat(), order.pk], salt=salt)
        return '?' + urlencode({**query, 'cursor': token})

    if not rows:
        return rows, '', ''
    first, last = rows[0], rows[-1]
    return rows, link('before', first) if has_previous else '', link('after', last) if has_next else ''


@never_cache
@workspace_required(permission='orders.view', require_outlet=True)
@require_GET
def orders(request):
    base = scoped(request)
    qs = base
    search, status = order_filters(request)
    params = order_query(request)
    tickets = KitchenTicketMaster.objects.filter(order_id=OuterRef('pk'))
    if search:
        match = Q(customer__name__icontains=search) | Q(customer__phone_number__icontains=search) | Q(dining_table__name__icontains=search)
        number = search.lstrip('#')
        if number.isascii() and number.isdecimal() and int(number) <= 2**63 - 1:
            match |= Q(order_number=int(number))
        qs = qs.filter(match)
    if status in OrderMaster.Status.values:
        qs = qs.filter(status=status)
    elif status:
        qs = qs.filter(Exists(tickets.filter(status=status)))

    priority = Case(*(When(status=value, then=Value(index)) for index, (value, _) in enumerate(KITCHEN_STATES)))
    listing = qs.select_related('customer', 'dining_table').only(
        'public_id', 'order_number', 'created_at', 'currency', 'total', 'mode', 'status',
        'customer__name', 'dining_table__name',
    ).annotate(kitchen_status=Subquery(tickets.order_by(priority).values('status')[:1]))
    rows, previous_url, next_url = order_pagination(
        listing, params, (request.workspace_organisation.pk, request.workspace_outlet.pk),
    )
    for order in rows:
        order.label = display_number(order)

    today = timezone.localdate()
    start = timezone.make_aware(datetime.combine(today, time.min))
    tomorrow = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    totals = base.aggregate(
        total=Count('pk'),
        cancelled=Count('pk', filter=Q(status=OrderMaster.Status.CANCELLED, updated_at__gte=start, updated_at__lt=tomorrow)),
    )
    kitchen_totals = KitchenTicketMaster.objects.filter(
        order__organisation=request.workspace_organisation, order__outlet=request.workspace_outlet,
        status__in=('preparing', 'ready'),
    ).aggregate(
        preparing=Count('order_id', distinct=True, filter=Q(status='preparing')),
        ready=Count('order_id', distinct=True, filter=Q(status='ready')),
    )
    return render(request, 'main/orders.html', {
        'page_name': 'orders', 'filters': ORDER_STATUSES, 'orders': rows, 'q': search, 'status': status,
        'previous_url': previous_url, 'next_url': next_url, 'order_query': urlencode(params),
        **totals, **kitchen_totals,
    })


@never_cache
@workspace_required(permission='orders.view', require_outlet=True)
@require_GET
def order_detail(request, order_id):
    order = get_object_or_404(scoped(request).select_related('customer', 'dining_table'), public_id=order_id)
    order.label = display_number(order)
    tickets = list(order.kitchen_tickets.order_by('number'))
    states = {ticket.status for ticket in tickets}
    order.kitchen_status = next((value for value, _ in KITCHEN_STATES if value in states), 'Not sent')
    query = urlencode(order_query(request))
    return render(request, 'main/orders.html', {
        'page_name': 'orders', 'detail_view': True, 'order': order, 'tickets': tickets, 'lines': order.lines.order_by('pk'),
        'back_url': reverse('main:orders') + ('?' + query if query else ''),
    })
