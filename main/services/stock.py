"""POS inventory checks; sale writes must be inside checkout's outer transaction."""
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from ..models import MenuItemMaster, InventoryStockBalanceMaster, InventoryStockMovementMaster
from ..inventory_management import record_stock_movement


def check_stock(organisation, outlet, lines, order_id=None):
    from django.db.models import Sum
    from ..models import KitchenTicketItemMaster
    ids = [line["item_id"] for line in lines]
    committed = KitchenTicketItemMaster.objects.filter(item_id__in=ids,
        ticket__order__organisation=organisation,ticket__order__outlet=outlet,ticket__order__status__in=['draft','held'])
    if order_id: committed = committed.exclude(ticket__order__public_id=order_id)
    reserved = dict(committed.values('item_id').annotate(q=Sum('quantity')).values_list('item_id','q'))
    items = MenuItemMaster.objects.filter(organisation=organisation, pk__in=ids, track_inventory=True)
    balances = {b.item_id: b for b in InventoryStockBalanceMaster.objects.filter(outlet=outlet, item_id__in=ids)}
    quantities = {l['item_id']: l['quantity'] for l in lines}
    for item in items:
        balance = balances.get(item.pk)
        if balance is None or balance.quantity_on_hand - reserved.get(item.pk, Decimal(0)) < quantities[item.pk]:
            raise ValidationError(f'{item.name}: only {max(Decimal(0), balance.quantity_on_hand - reserved.get(item.pk, Decimal(0))) if balance else 0} {item.stock_unit} available.')
    return {item_id: balance.pk for item_id, balance in balances.items()}


def deduct_sale_stock(order, lines, *, checked_balances):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('Sale stock must be deducted inside checkout.')
    quantities = {l['item_id']: l['quantity'] for l in lines}
    # The stock movement locks the balance for this outlet and item.
    items = MenuItemMaster.objects.filter(
        organisation=order.organisation, pk__in=quantities, track_inventory=True,
    ).order_by("pk")
    for item in items:
        record_stock_movement(item=item, outlet=order.outlet,
            movement_type=InventoryStockMovementMaster.SALE, quantity=quantities[item.pk],
            user=order.created_by, reference=str(order.public_id), notes='POS sale',
            checked_balance_id=checked_balances.get(item.pk))
