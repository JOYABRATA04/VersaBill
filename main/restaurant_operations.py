"""Outlet-scoped restaurant operations using existing workspace permissions."""
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse, HttpResponseBadRequest
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.contrib import messages
from .access_control import workspace_required, has_permission
from .models import DiningTableMaster, KitchenTicketMaster, OrderMaster, OutletMaster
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

@workspace_required(permission='orders.view',require_outlet=True)
@require_GET
def kitchen(request):
    tickets=list(KitchenTicketMaster.objects.filter(order__in=scoped(request),status__in=['new','preparing','ready']).select_related('order','order__dining_table').prefetch_related('items').order_by('created_at'))
    for t in tickets: t.label=display_number(t.order)+f' / KOT {t.number:02d}'
    columns=[{'title':title,'state':state,'css':css,'action':action,'tickets':[t for t in tickets if t.status==state]} for state,title,css,action in [('new','New orders','new','Start preparing'),('preparing','Preparing','prep','Mark ready'),('ready','Ready to serve','ready','Served')]]
    return render(request,'main/kitchen.html',{'page_name':'kitchen','columns':columns,'can_manage':has_permission(request.workspace_membership,'kitchen.update')})

@workspace_required(permission='kitchen.update',require_outlet=True)
@require_POST
@transaction.atomic
def advance(request,pk):
    if request.POST.get('outlet_id')!=str(request.workspace_outlet.pk): return HttpResponseBadRequest('Outlet changed.')
    OutletMaster.objects.select_for_update().get(pk=request.workspace_outlet.pk)
    ticket=get_object_or_404(KitchenTicketMaster.objects.select_for_update(),pk=pk,order__in=scoped(request))
    transitions={'new':('preparing','started_at'),'preparing':('ready','ready_at'),'ready':('served','served_at')}
    if ticket.status==request.POST.get('expected') and ticket.status in transitions:
        ticket.status,field=transitions[ticket.status];setattr(ticket,field,timezone.now());ticket.save(update_fields=['status',field])
    return redirect('main:kitchen')

@workspace_required(permission='orders.view',require_outlet=True)
@require_GET
def kot_print(request,pk):
    ticket=get_object_or_404(KitchenTicketMaster.objects.select_related('order','order__dining_table'),pk=pk,order__in=scoped(request))
    return render(request,'main/kot_print.html',{'ticket':ticket,'number':display_number(ticket.order)})

@workspace_required(permission='orders.view',require_outlet=True)
@require_GET
def orders(request):
    qs=scoped(request); search=request.GET.get('q','').strip()[:100]; status=request.GET.get('status','')
    if search:
        match=Q(customer__name__icontains=search)|Q(customer__phone_number__icontains=search)|Q(dining_table__name__icontains=search)
        if search.lstrip('#').isdigit(): match|=Q(order_number=int(search.lstrip('#')))
        qs=qs.filter(match)
    if status in ['draft','held','completed','cancelled']: qs=qs.filter(status=status)
    elif status in ['new','preparing','ready','served']: qs=qs.filter(kitchen_tickets__status=status).distinct()
    page=Paginator(qs.select_related('customer','dining_table').prefetch_related('kitchen_tickets','lines').order_by('-created_at','-pk'),25).get_page(request.GET.get('page'))
    for o in page:
        o.label=display_number(o); states={t.status for t in o.kitchen_tickets.all()};o.kitchen_status=next((s for s in ['new','preparing','ready','served'] if s in states),'Not sent')
    base=scoped(request)
    return render(request,'main/orders.html',{'page_name':'orders','filters':[(x,x.title()) for x in ['draft','held','completed','cancelled','new','preparing','ready','served']],'orders':page,'q':search,'status':status,'total':base.count(),'preparing':base.filter(kitchen_tickets__status='preparing').distinct().count(),'ready':base.filter(kitchen_tickets__status='ready').distinct().count(),'cancelled':base.filter(status='cancelled',updated_at__date=timezone.localdate()).count()})
