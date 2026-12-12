"""POS inventory checks; sale writes must be inside checkout's outer transaction."""
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from ..models import (InventoryStockBalanceMaster, InventoryStockMovementMaster,
                      KitchenTicketItemMaster, MenuItemMaster, OrderMaster, OutletMaster)


def lock_stock_outlet(outlet):
    """Serialize reservation changes and physical stock outflows on the outlet."""
    locked = OutletMaster.objects.select_for_update().filter(
        pk=outlet.pk, organisation_id=outlet.organisation_id, is_active=True,
    ).only("pk").first()
    if locked is None:
        raise ValidationError("The outlet is no longer active.")


def reserved_stock(organisation_id, outlet_id, item_ids, *, excluding_order=None):
    committed = KitchenTicketItemMaster.objects.filter(
        item_id__in=item_ids,
        ticket__order__organisation_id=organisation_id,
        ticket__order__outlet_id=outlet_id,
        ticket__order__status__in=(OrderMaster.Status.DRAFT, OrderMaster.Status.HELD),
    )
    if excluding_order:
        committed = committed.exclude(ticket__order__public_id=excluding_order)
    return dict(committed.values("item_id").annotate(quantity=Sum("quantity"))
                .values_list("item_id", "quantity"))


def check_stock(organisation, outlet, lines, order_id=None):
    quantities = {line['item_id']: line['quantity'] for line in lines}
    items = list(MenuItemMaster.objects.filter(organisation=organisation, pk__in=quantities, track_inventory=True)
        .values_list('pk', 'name', 'stock_unit'))
    if not items:
        return {}
    ids = [item_id for item_id, _, _ in items]
    reserved = reserved_stock(organisation.pk, outlet.pk, ids, excluding_order=order_id)
    balances = {item_id: (balance_id, on_hand) for item_id, balance_id, on_hand in
        InventoryStockBalanceMaster.objects.filter(outlet=outlet, item_id__in=ids).values_list('item_id', 'pk', 'quantity_on_hand')}
    checked_balances = {}
    for item_id, name, unit in items:
        balance_id, on_hand = balances.get(item_id, (None, Decimal(0)))
        available = on_hand - reserved.get(item_id, Decimal(0))
        if balance_id is None or available < quantities[item_id]:
            raise ValidationError(f'{name}: only {max(Decimal(0), available)} {unit} available.')
        checked_balances[item_id] = balance_id
    return checked_balances


def deduct_sale_stock(order, lines, *, checked_balances):
    from ..inventory_management import record_stock_movement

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
