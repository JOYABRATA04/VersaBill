from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum, Max
from ..models import DiningTableMaster, OrderMaster, KitchenTicketMaster, KitchenTicketItemMaster, OrganisationMaster


def enabled(org):
    category = OrganisationMaster.category_value(org.business_category)
    if category is None:
        # Existing custom profiles must keep their kitchen and tax behaviour.
        return any(word in org.business_category.casefold() for word in ("restaurant", "cafe", "café", "food"))
    return category in {"Café / Restaurant", "Restaurant", "Bakery / Food business"}


def uses_dining_tables(organisation, outlet):
    return enabled(organisation) or DiningTableMaster.objects.filter(outlet=outlet, is_active=True).exists()


def active_orders(qs):
    return qs.filter(Q(status__in=['draft','held']) | Q(status='completed', kitchen_tickets__status__in=['new','preparing','ready'])).distinct()


def assign_table(order, data, mode):
    # Checkout and draft writes lock the outlet before assigning a table.
    value = data.get('table_id') or None
    if mode != 'dine_in':
        if value and not enabled(order.organisation):
            raise ValidationError('Dining tables unavailable.')
        if order.dining_table_id and order.pk and order.kitchen_tickets.exists():
            raise ValidationError('Cannot change a sent dining order to another mode.')
        order.dining_table = None
        return
    if not value:
        if uses_dining_tables(order.organisation, order.outlet):
            raise ValidationError('Select a dining table.')
        order.dining_table = None
        return
    table = DiningTableMaster.objects.select_for_update().filter(pk=value,outlet=order.outlet,is_active=True).first()
    if not table: raise ValidationError('Table unavailable.')
    if order.pk and order.dining_table_id != table.pk and order.kitchen_tickets.exists():
        raise ValidationError('Cannot move a sent order to another table.')
    if active_orders(table.orders.all()).exclude(pk=order.pk).exists():
        raise ValidationError('Table occupied. Open the running order instead.')
    order.dining_table = table


def sent_quantities(order):
    return dict(KitchenTicketItemMaster.objects.filter(ticket__order=order).values('item_id').annotate(q=Sum('quantity')).values_list('item_id','q')) if order.pk else {}


def validate_sent(order, lines):
    quantities = {l['item_id']:l['quantity'] for l in lines}
    sent = sent_quantities(order)
    for item, qty in sent.items():
        if quantities.get(item,Decimal(0)) < qty:
            raise ValidationError('Previously sent food cannot be removed. Ask a manager to reconcile the order.')
    return sent


def send_delta(order, lines, *, sent):
    delta = [(l,l['quantity']-sent.get(l['item_id'],Decimal(0))) for l in lines]
    delta = [(l,q) for l,q in delta if q>0]
    if not delta: return None
    number = (order.kitchen_tickets.aggregate(n=Max('number'))['n'] or 0)+1
    ticket = KitchenTicketMaster.objects.create(order=order,number=number,note=order.note)
    KitchenTicketItemMaster.objects.bulk_create([KitchenTicketItemMaster(ticket=ticket,item_id=l['item_id'],item_name=l['item_name'],quantity=q) for l,q in delta])
    return ticket
