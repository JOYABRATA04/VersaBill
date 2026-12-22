"""Import only facts still present in the original POS ledgers."""
from django.core.management.base import BaseCommand
from django.db.models import Prefetch

from main import pos_activity as activity
from main.models import (KitchenTicketMaster, OrderItemMaster, OrderMaster, OrderPaymentMaster,
                         PaymentConfirmation, PaymentRefund, POSAction, ReceiptDispatch)

Kind = POSAction.Kind


def batches(queryset, size=50):
    # Bound both the scan and related lookups, including on buffered MySQL drivers.
    limit = queryset.order_by("-pk").values_list("pk", flat=True).first()
    cursor = 0
    while limit and cursor < limit:
        rows = list(queryset.filter(pk__gt=cursor, pk__lte=limit).order_by("pk")[:size])
        if not rows:
            break
        yield rows
        cursor = rows[-1].pk


def order_history(batch):
    existing = set(POSAction.objects.filter(source_key__in=[f"open:{o.pk}" for o in batch])
                   .values_list("source_key", flat=True))
    for order in batch:
        if f"open:{order.pk}" not in existing:
            yield activity.opened(order, order.created_by, historical=True)
            if not order.completed_at:
                # Updated time is evidence of the last known state, not of who changed it.
                yield activity.event(order, None, Kind.SNAPSHOT, key=f"baseline:{order.pk}",
                                     at=order.updated_at, items=activity.line_items(order.lines.all()))
        yield from activity.sale_events(order, None, order.payments.all(), order.lines.all(),
                                        getattr(order, "invoice", None))


def kitchen_history(batch):
    for ticket in batch:
        for kind, at in ((Kind.KOT, ticket.created_at), (Kind.PREPARING, ticket.started_at),
                         (Kind.READY, ticket.ready_at), (Kind.SERVED, ticket.served_at)):
            if at:
                row = activity.kitchen_event(ticket.order, None, ticket, kind, at, historical=True)
                if kind == Kind.KOT:
                    row.items = [{"item_name": line.item_name, "item_id": str(line.item_id),
                                  "quantity": str(line.quantity)} for line in ticket.items.all()]
                yield row


def dispatch_history(batch):
    for dispatch in batch:
        invoice = dispatch.invoice
        yield activity.receipt_event(invoice.order, dispatch.actor, invoice, dispatch,
                                     Kind.PRINT, dispatch.created_at)
        if dispatch.state != ReceiptDispatch.State.AUTHORIZED:
            yield activity.receipt_event(invoice.order, dispatch.actor, invoice, dispatch,
                                         dispatch.state, dispatch.updated_at)


class Command(BaseCommand):
    help = "Import known order, payment, kitchen and receipt history. Safe to resume or rerun."

    def handle(self, *args, **options):
        orders = OrderMaster.objects.select_related("created_by", "invoice").defer(
            "customer_snapshot", "seller_snapshot", "delivery_address", "note",
        ).prefetch_related(
            Prefetch("payments", queryset=OrderPaymentMaster.objects.order_by("pk")),
            Prefetch("lines", queryset=OrderItemMaster.objects.order_by("pk")),
        )
        sources = (
            (orders, order_history),
            (KitchenTicketMaster.objects.select_related("order").prefetch_related("items"), kitchen_history),
            (ReceiptDispatch.objects.select_related("invoice__order", "actor"), dispatch_history),
            (PaymentConfirmation.objects.all(), lambda rows: (activity.provider_event(c) for c in rows)),
            (PaymentRefund.objects.select_related("confirmation"),
             lambda rows: (activity.provider_event(r.confirmation, r) for r in rows)),
        )
        count = 0
        for queryset, build in sources:
            for batch in batches(queryset):
                events = list(build(batch))
                for start in range(0, len(events), 100):
                    group = events[start:start + 100]
                    known = set(POSAction.objects.filter(source_key__in=[e.source_key for e in group])
                                .values_list("source_key", flat=True))
                    missing = [e for e in group if e.source_key not in known]
                    for entry in missing:
                        entry.imported = True
                    if missing:
                        POSAction.objects.bulk_create(missing, batch_size=20)
                        count += len(missing)
        self.stdout.write(f"Imported {count} POS actions.")
