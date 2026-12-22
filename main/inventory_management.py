from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .live import publish
from .services.stock import lock_stock_outlet, reserved_stock
from .access_control import workspace_required, organisation_scope_active
from .models import (
    MenuItemMaster,
    InventoryStockBalanceMaster,
    InventoryStockMovementMaster,
)


ZERO = Decimal("0.000")
THREE_PLACES = Decimal("0.001")
# DecimalField(max_digits=14, decimal_places=3) -> 11 integer digits.
MAX_QUANTITY = Decimal("99999999999.999")


def parse_quantity(value):
    """Parse a non-negative quantity with at most 3 decimal places."""
    try:
        quantity = Decimal(str(value).strip())

        if not quantity.is_finite() or quantity < ZERO:
            raise InvalidOperation

        if quantity > MAX_QUANTITY:
            raise ValidationError("Quantity is too large.")

        if quantity != quantity.quantize(THREE_PLACES):
            raise ValidationError("Quantity can have at most 3 decimal places.")

        return quantity.quantize(THREE_PLACES)

    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError("Enter a valid non-negative quantity.")


def _check_capacity(quantity):
    if quantity > MAX_QUANTITY:
        raise ValidationError("The resulting stock quantity is too large.")


def _stock_notice(outlet, balance, before, old_level):
    # Only low stock, a change while low, or recovery changes the inbox.
    if before <= (old_level or ZERO) or balance.quantity_on_hand <= (balance.reorder_level or ZERO):
        publish(f"stock:{outlet.organisation_id}:{outlet.pk}")


def _locked_balance(item, outlet):
    """Get or create a balance, then lock it for the current transaction."""
    balance, _ = InventoryStockBalanceMaster.objects.get_or_create(
        item=item,
        outlet=outlet,
        defaults={"quantity_on_hand": ZERO},
    )

    return (
        InventoryStockBalanceMaster.objects
        .select_for_update()
        .get(pk=balance.pk)
    )


def _validate_item_outlet(item, outlet):
    if item.organisation_id != outlet.organisation_id:
        raise ValidationError(
            "The selected item and outlet do not belong to the same organisation."
        )

    if not item.track_inventory:
        raise ValidationError(
            f"Stock tracking is not enabled for {item.name}."
        )


def _save_movement(
    *,
    item,
    outlet,
    movement_type,
    quantity,
    before,
    after,
    user,
    notes="",
    reference="",
    transfer_reference=None,
):
    movement = InventoryStockMovementMaster(
        item=item,
        outlet=outlet,
        movement_type=movement_type,
        quantity=quantity,
        balance_before=before,
        balance_after=after,
        created_by=user,
        notes=notes,
        reference=reference,
        transfer_reference=transfer_reference,
    )
    movement.full_clean()
    movement.save()
    return movement


def record_stock_movement(
    *,
    item,
    outlet,
    movement_type,
    quantity,
    user,
    notes="",
    reference="",
    checked_balance_id=None,
):
    """
    Record a single stock movement.

    All quantities are positive. Movement type determines direction.
    Negative stock is not allowed.
    """

    # Checkout owns the outer rollback and has already located the balance.
    with transaction.atomic(savepoint=checked_balance_id is None):
        _validate_item_outlet(item, outlet)

        quantity = parse_quantity(quantity)

        if quantity <= ZERO:
            raise ValidationError("Quantity must be greater than zero.")

        allowed_types = {
            InventoryStockMovementMaster.OPENING,
            InventoryStockMovementMaster.STOCK_IN,
            InventoryStockMovementMaster.STOCK_OUT,
            InventoryStockMovementMaster.SALE,
            InventoryStockMovementMaster.RETURN_IN,
            InventoryStockMovementMaster.WASTAGE,
        }

        if movement_type not in allowed_types:
            raise ValidationError("Unsupported stock movement type.")

        outflow = movement_type in (
            InventoryStockMovementMaster.STOCK_OUT,
            InventoryStockMovementMaster.WASTAGE,
            InventoryStockMovementMaster.SALE,
        )
        # Checkout already owns the outlet lock and checked the full order.
        if outflow and checked_balance_id is None:
            lock_stock_outlet(outlet)
        balance = None
        if checked_balance_id is not None:
            try:
                balance = InventoryStockBalanceMaster.objects.select_for_update().get(
                    pk=checked_balance_id, item=item, outlet=outlet,
                )
            except InventoryStockBalanceMaster.DoesNotExist:
                pass
        if balance is None:
            balance = _locked_balance(item, outlet)
        before = balance.quantity_on_hand

        if movement_type == InventoryStockMovementMaster.OPENING:
            if (
                before != ZERO
                or InventoryStockMovementMaster.objects.filter(
                    item=item,
                    outlet=outlet,
                ).exists()
            ):
                raise ValidationError(
                    "Opening stock can only be recorded once, before other movements."
                )

            after = quantity

        elif movement_type in (
            InventoryStockMovementMaster.STOCK_IN,
            InventoryStockMovementMaster.RETURN_IN,
        ):
            after = before + quantity
            _check_capacity(after)

        else:
            reserved = ZERO if checked_balance_id is not None else reserved_stock(
                item.organisation_id, outlet.pk, [item.pk],
            ).get(item.pk, ZERO)
            available = max(ZERO, before - reserved)
            if quantity > available:
                raise ValidationError(
                    f"Insufficient unreserved stock. Available: {available} {item.stock_unit}."
                )

            after = before - quantity

        balance.quantity_on_hand = after
        balance.save(update_fields=["quantity_on_hand", "updated_at"])
        _stock_notice(outlet, balance, before, balance.reorder_level)

        _save_movement(
            item=item,
            outlet=outlet,
            movement_type=movement_type,
            quantity=quantity,
            before=before,
            after=after,
            user=user,
            notes=notes,
            reference=reference,
        )

        return balance


@transaction.atomic
def adjust_stock_count(
    *,
    item,
    outlet,
    physical_count,
    user,
    notes="",
):
    """
    Reconcile the system quantity with the physically counted quantity.

    The ledger records only the difference, not the full physical count.
    """

    _validate_item_outlet(item, outlet)

    physical_count = parse_quantity(physical_count)
    lock_stock_outlet(outlet)
    balance = _locked_balance(item, outlet)

    before = balance.quantity_on_hand
    difference = physical_count - before

    if difference == ZERO:
        raise ValidationError(
            "The physical count matches the current stock. No adjustment is needed."
        )

    if difference > ZERO:
        movement_type = InventoryStockMovementMaster.ADJUSTMENT_IN
        quantity = difference
    else:
        movement_type = InventoryStockMovementMaster.ADJUSTMENT_OUT
        quantity = abs(difference)

    reserved = reserved_stock(item.organisation_id, outlet.pk, [item.pk]).get(item.pk, ZERO)
    if physical_count < reserved:
        shortage = f"Kitchen reservation shortage: {reserved - physical_count} {item.stock_unit}."
        notes = f"{notes} {shortage}".strip()

    balance.quantity_on_hand = physical_count
    _stock_notice(outlet, balance, before, balance.reorder_level)
    balance.save(update_fields=["quantity_on_hand", "updated_at"])

    _save_movement(
        item=item,
        outlet=outlet,
        movement_type=movement_type,
        quantity=quantity,
        before=before,
        after=physical_count,
        user=user,
        notes=notes,
    )

    return balance


@transaction.atomic
def set_reorder_level(*, item, outlet, reorder_level):
    """
    Set (or clear, when blank) the low-stock threshold for one item at one outlet.
    This is configuration, not a stock movement, so no ledger row is written.
    """

    _validate_item_outlet(item, outlet)

    value = None

    if str(reorder_level).strip() != "":
        value = parse_quantity(reorder_level)

    balance = _locked_balance(item, outlet)
    old_level = balance.reorder_level
    if old_level == value:
        return balance
    balance.reorder_level = value
    _stock_notice(outlet, balance, balance.quantity_on_hand, old_level)
    balance.save(update_fields=["reorder_level", "updated_at"])

    return balance


@transaction.atomic
def transfer_stock(
    *,
    item,
    source_outlet,
    destination_outlet,
    quantity,
    user,
    notes="",
):
    """
    Transfer stock between two outlets in the same organisation.

    Both sides are committed together. If either movement fails,
    the entire transfer is rolled back.
    """

    _validate_item_outlet(item, source_outlet)
    _validate_item_outlet(item, destination_outlet)

    if source_outlet.pk == destination_outlet.pk:
        raise ValidationError(
            "Source and destination outlets must be different."
        )

    if source_outlet.organisation_id != destination_outlet.organisation_id:
        raise ValidationError(
            "Stock cannot be transferred between different organisations."
        )

    if not destination_outlet.is_active:
        raise ValidationError("The destination outlet is not active.")

    quantity = parse_quantity(quantity)

    if quantity <= ZERO:
        raise ValidationError("Transfer quantity must be greater than zero.")

    # Create missing balances, then lock both in a consistent order
    # to reduce deadlock risk.
    outlets = sorted(
        [source_outlet, destination_outlet],
        key=lambda outlet: outlet.pk,
    )

    for outlet in outlets:
        lock_stock_outlet(outlet)

    for outlet in outlets:
        InventoryStockBalanceMaster.objects.get_or_create(
            item=item,
            outlet=outlet,
            defaults={"quantity_on_hand": ZERO},
        )

    balances = {
        balance.outlet_id: balance
        for balance in (
            InventoryStockBalanceMaster.objects
            .select_for_update()
            .filter(item=item, outlet__in=outlets)
            .order_by("outlet_id")
        )
    }

    source_balance = balances[source_outlet.pk]
    destination_balance = balances[destination_outlet.pk]

    source_before = source_balance.quantity_on_hand
    destination_before = destination_balance.quantity_on_hand

    reserved = reserved_stock(item.organisation_id, source_outlet.pk, [item.pk]).get(item.pk, ZERO)
    available = max(ZERO, source_before - reserved)
    if quantity > available:
        raise ValidationError(
            f"Insufficient unreserved stock at {source_outlet.name}. "
            f"Available: {available} {item.stock_unit}."
        )

    source_after = source_before - quantity
    destination_after = destination_before + quantity
    _check_capacity(destination_after)

    source_balance.quantity_on_hand = source_after
    destination_balance.quantity_on_hand = destination_after

    source_balance.save(update_fields=["quantity_on_hand", "updated_at"])
    destination_balance.save(update_fields=["quantity_on_hand", "updated_at"])

    _stock_notice(source_outlet, source_balance, source_before, source_balance.reorder_level)
    _stock_notice(destination_outlet, destination_balance, destination_before, destination_balance.reorder_level)
    transfer_reference = uuid4()

    _save_movement(
        item=item,
        outlet=source_outlet,
        movement_type=InventoryStockMovementMaster.TRANSFER_OUT,
        quantity=quantity,
        before=source_before,
        after=source_after,
        user=user,
        notes=notes,
        transfer_reference=transfer_reference,
        reference=f"Transfer to {destination_outlet.code}",
    )

    _save_movement(
        item=item,
        outlet=destination_outlet,
        movement_type=InventoryStockMovementMaster.TRANSFER_IN,
        quantity=quantity,
        before=destination_before,
        after=destination_after,
        user=user,
        notes=notes,
        transfer_reference=transfer_reference,
        reference=f"Transfer from {source_outlet.code}",
    )

    return transfer_reference


@workspace_required(
    permission="inventory.view",
    require_outlet=True,
    allow_organisation_scope=True,
)
def inventory_page(request):
    organisation = request.workspace_organisation
    outlet = request.workspace_outlet

    if organisation_scope_active(request, request.workspace_membership, request.workspace_outlets):
        balances = InventoryStockBalanceMaster.objects.filter(
            outlet__in=request.workspace_outlets,
            item__organisation=organisation,
        ).select_related("item", "outlet").order_by("outlet__name", "item__name")
        movements = InventoryStockMovementMaster.objects.filter(
            outlet__in=request.workspace_outlets,
            item__organisation=organisation,
        ).select_related("item", "outlet", "created_by").order_by("-created_at", "-pk")[:100]
        return render(request, "main/organisation-inventory.html", {
            "balances": balances, "movements": movements,
        })

    items = list(
        MenuItemMaster.objects.filter(
            organisation=organisation,
            is_active=True,
            track_inventory=True,
        ).order_by("name")
    )

    balances = {
        balance.item_id: balance
        for balance in InventoryStockBalanceMaster.objects.filter(
            outlet=outlet,
            item__organisation=organisation,
        )
    }

    for item in items:
        item.stock_balance = balances.get(item.pk)

        item.stock_missing = item.stock_balance is None
        item.is_out_of_stock = bool(item.stock_balance and item.stock_balance.quantity_on_hand <= ZERO)
        item.has_reorder_level = bool(
            item.stock_balance
            and item.stock_balance.reorder_level is not None
        )

        item.is_low_stock = bool(
            item.has_reorder_level and not item.is_out_of_stock
            and item.stock_balance.quantity_on_hand
            <= item.stock_balance.reorder_level
        )

    movements = (
        InventoryStockMovementMaster.objects
        .filter(
            outlet=outlet,
            item__organisation=organisation,
        )
        .select_related("item", "created_by")
        .order_by("-created_at", "-pk")[:100]
    )

    return render(
        request,
        "main/inventory.html",
        {
            "page_name": "inventory",
            "outlet": outlet,
            "items": items,
            "movements": movements,
            "outlets": request.workspace_outlets.exclude(pk=outlet.pk),
        },
    )


@require_POST
@workspace_required(
    permission="inventory.manage",
    require_outlet=True,
)
def inventory_action(request):
    organisation = request.workspace_organisation
    source_outlet = request.workspace_outlet
    user = request.user

    item_id = request.POST.get("item", "").strip()
    action = request.POST.get("action", "").strip()
    quantity_value = request.POST.get("quantity", "").strip()
    physical_count_value = request.POST.get("physical_count", "").strip()
    reorder_value = request.POST.get("reorder_level", "").strip()
    notes = request.POST.get("notes", "").strip()[:1000]

    try:
        if not item_id.isdecimal():
            raise ValidationError("Please select an item.")

        item = MenuItemMaster.objects.filter(
            pk=int(item_id),
            organisation=organisation,
            track_inventory=True,
        ).first()

        if item is None:
            raise ValidationError("The selected item was not found.")

        if action == "adjustment":
            adjust_stock_count(
                item=item,
                outlet=source_outlet,
                physical_count=physical_count_value,
                user=user,
                notes=notes,
            )
            message = "Physical stock count reconciled successfully."

        elif action == "reorder_level":
            set_reorder_level(
                item=item,
                outlet=source_outlet,
                reorder_level=reorder_value,
            )
            message = "Reorder level updated successfully."

        elif action == "transfer":
            destination_id = request.POST.get("destination_outlet", "").strip()

            if not destination_id.isdecimal():
                raise ValidationError("Please select a destination outlet.")

            destination_outlet = request.workspace_outlets.filter(
                pk=int(destination_id),
                organisation=organisation,
            ).first()

            if destination_outlet is None:
                raise ValidationError("The destination outlet was not found.")

            transfer_stock(
                item=item,
                source_outlet=source_outlet,
                destination_outlet=destination_outlet,
                quantity=quantity_value,
                user=user,
                notes=notes,
            )
            message = "Stock transferred successfully."

        else:
            movement_types = {
                "opening": InventoryStockMovementMaster.OPENING,
                "stock_in": InventoryStockMovementMaster.STOCK_IN,
                "stock_out": InventoryStockMovementMaster.STOCK_OUT,
                "return_in": InventoryStockMovementMaster.RETURN_IN,
                "wastage": InventoryStockMovementMaster.WASTAGE,
            }

            movement_type = movement_types.get(action)

            if not movement_type:
                raise ValidationError("Select a valid stock operation.")

            record_stock_movement(
                item=item,
                outlet=source_outlet,
                movement_type=movement_type,
                quantity=quantity_value,
                user=user,
                notes=notes,
            )

            message = "Stock movement recorded successfully."

        messages.success(request, message)

    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))

    except (InvalidOperation, ValueError):
        messages.error(request, "Please enter a valid quantity.")

    return redirect("main:inventory")
