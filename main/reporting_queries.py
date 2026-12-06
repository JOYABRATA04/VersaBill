"""Read-only aggregates for already scoped orders."""
from datetime import date, timedelta, timezone
from decimal import Decimal

from django.conf import settings
from django.db import connections
from django.db.models import Count, DateTimeField, ExpressionWrapper, F, Sum
from django.db.models.functions import TruncDate

from .models import OrderPaymentMaster, PaymentRefund

ZERO = Decimal('0.00')
IST_OFFSET = timedelta(hours=5, minutes=30)


def completed_day(qs, first, local_tz):
    db = connections[qs.db]
    if db.vendor != 'mysql':
        return TruncDate('completed_at', tzinfo=local_tz)
    # Modern IST has a fixed offset. Shift UTC explicitly so MySQL does not
    # need named timezone tables. Use aware ranges for older/custom setups.
    if not settings.USE_TZ or db.timezone != timezone.utc or first < date(1970, 1, 1):
        return None
    shifted = ExpressionWrapper(F('completed_at') + IST_OFFSET, output_field=DateTimeField())
    return TruncDate(shifted, tzinfo=timezone.utc)


def payment_activity(orders, *group):
    """Return gross tenders and linked provider refunds by original sale date."""
    rows = list(OrderPaymentMaster.objects.filter(order__in=orders).order_by().values(*group).annotate(
        gross=Sum('amount'), transactions=Count('pk'),
    ))
    refund_path = 'confirmation__order_payment__'
    refunds = PaymentRefund.objects.filter(
        confirmation__order_payment__order__in=orders,
        confirmation__organisation_id=F(refund_path + 'order__organisation_id'),
        confirmation__outlet_id=F(refund_path + 'order__outlet_id'),
        confirmation__currency=F(refund_path + 'order__currency'),
    ).order_by().values(*(refund_path + field for field in group)).annotate(total=Sum('amount'))
    by_group = {tuple(row[refund_path + field] for field in group): row['total'] for row in refunds}
    for row in rows:
        row['refunded'] = by_group.get(tuple(row[field] for field in group), ZERO)
        row['collected'] = row['gross'] - row['refunded']
    return rows
