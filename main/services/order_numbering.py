"""Daily outlet ticket number; internal UUID remains the authoritative identity."""
from zoneinfo import ZoneInfo
from django.db import transaction
from django.utils import timezone
from ..models import OrderSequenceMaster


def assign_number(order):
    if order.order_number is not None:
        return
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('Order sequence requires atomic transaction.')
    day = timezone.now().astimezone(ZoneInfo('Asia/Kolkata')).date()
    seq, _ = OrderSequenceMaster.objects.select_for_update().get_or_create(outlet=order.outlet, business_date=day)
    seq.last_number += 1
    seq.save(update_fields=['last_number'])
    order.business_date, order.order_number = day, seq.last_number


def display_number(order):
    return f'#{order.order_number:04d}' if order.order_number is not None else f'Legacy #{order.pk}'
