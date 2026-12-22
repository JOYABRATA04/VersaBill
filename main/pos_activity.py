"""Build only allowlisted POS journal entries, inside the originating transaction."""
from decimal import Decimal

from django.utils import timezone

from .models import POSAction

Kind = POSAction.Kind
LINE_FIELDS = ("item_id", "item_name", "quantity", "stock_unit", "unit_price", "subtotal",
               "packaging", "discount", "taxable_value", "hsn_sac_code", "tax_treatment",
               "gst_rate", "gst_amount", "cess_rate", "cess_amount", "total")


def line_items(lines):
    return [{key: str(line[key] if isinstance(line, dict) else getattr(line, key))
             for key in LINE_FIELDS} for line in lines]


def event(order, actor, kind, *, key=None, at=None, snapshot=True, **values):
    details = values.setdefault("details", {})
    if snapshot:
        values.update(status=order.status, mode=order.mode, total=order.total,
                      discount=order.discount, coupon=order.coupon_code,
                      gst=order.gst_amount, cess=order.cess_amount)
        details.update(subtotal=str(order.subtotal), packaging=str(order.packaging),
                       billing=order.billing_mode, pricing=order.price_mode,
                       table_id=order.dining_table_id, business_date=str(order.business_date or ""))
    return POSAction(
        kind=kind, occurred_at=at or timezone.now(), source_key=key,
        organisation_id=order.organisation_id, outlet_id=order.outlet_id,
        order_uuid=order.public_id, order_number=order.order_number, currency=order.currency,
        actor_id=actor.pk if actor else None,
        actor_label=(actor.get_full_name() or actor.get_username())[:300] if actor else "",
        **values,
    )


def opened(order, actor, *, historical=False):
    return event(order, actor, Kind.CREATED, at=order.created_at, key=f"open:{order.pk}",
                 snapshot=not historical)


def kitchen_event(order, actor, ticket, kind, at, *, historical=False):
    return event(order, actor, kind, key=f"ticket:{ticket.pk}:{kind}", at=at,
                 snapshot=not historical, details={"ticket": ticket.number})


def sent_event(order, actor, ticket, lines, sent):
    row = kitchen_event(order, actor, ticket, Kind.KOT, ticket.created_at)
    row.items = [
        {"item_name": line["item_name"], "item_id": str(line["item_id"]),
         "quantity": str(line["quantity"] - sent.get(line["item_id"], 0))}
        for line in lines if line["quantity"] > sent.get(line["item_id"], 0)
    ]
    return row


def saved(order, actor, previous, changes, lines, lines_changed, ticket, sent):
    rows = []
    if previous is None:
        rows.append(opened(order, actor))
    if order.status == "held" and previous != "held":
        rows.append(event(order, actor, Kind.HELD, at=order.updated_at))
    elif previous == "held" and order.status == "draft":
        rows.append(event(order, actor, Kind.RESUMED, at=order.updated_at))
    elif previous is not None:
        rows.append(event(order, actor, Kind.UPDATED, at=order.updated_at))
    if lines_changed:
        rows[-1].items = line_items(lines)
    rows[-1].details["changed"] = sorted(changes)
    if ticket:
        rows.append(sent_event(order, actor, ticket, lines, sent))
    POSAction.objects.bulk_create(rows)


def invoice_event(order, actor, invoice):
    return event(order, actor, Kind.INVOICE, key=f"invoice:{invoice.pk}", at=invoice.issued_at,
                 invoice=invoice.number)


def sale_events(order, actor, payments, lines, invoice):
    # Use order + sequence rather than auto-generated payment IDs. MySQL
    # need not return primary keys for bulk_create.
    number = invoice.number if invoice else ""
    for index, payment in enumerate(payments):
        yield event(order, actor, Kind.PAYMENT, at=payment.created_at,
                    key=f"tender:{order.pk}:{index}", amount=payment.amount,
                    method=payment.method_name, invoice=number, details={
                        "category": payment.method_category, "verification": payment.verification_label,
                        "reference": payment.reference, "cash_received": str(payment.cash_received or ""),
                        "change_given": str(payment.change_given) if payment.change_given is not None else "",
                    })
    if order.completed_at:
        # On direct sales the business timestamp is assigned before the first
        # INSERT. Record the live action after the invoice and tenders exist.
        details = {"completed_at": order.completed_at.isoformat()}
        if invoice and isinstance(invoice.snapshot, dict):
            for field in ("cgst", "sgst", "igst", "unallocated_gst", "taxable_value", "financial_year"):
                if field in invoice.snapshot:
                    details[field] = invoice.snapshot[field]
        yield event(order, actor, Kind.CHECKOUT, key=f"sale:{order.pk}", at=timezone.now() if actor else order.completed_at,
                    invoice=number, paid=sum((p.amount for p in payments), Decimal("0.00")),
                    items=line_items(lines), details=details)
    if invoice:
        yield invoice_event(order, actor, invoice)


def receipt_event(order, actor, invoice, dispatch, kind, at):
    stage = "start" if kind in (Kind.PRINT, Kind.REPRINT) else "outcome"
    return event(order, actor, kind, key=f"dispatch:{dispatch.pk}:{stage}", at=at,
                 invoice=invoice.number, details={"channel": dispatch.channel, "dispatch_id": dispatch.pk})


def provider_event(confirmation, refund=None):
    source = refund or confirmation
    kind = Kind.REFUND if refund else Kind.SETTLED
    return POSAction(
        organisation_id=confirmation.organisation_id, outlet_id=confirmation.outlet_id,
        order_uuid=confirmation.order_id, occurred_at=source.received_at, kind=kind,
        source_key=f"{kind}:{source.pk}", amount=source.amount, currency=confirmation.currency,
        actor_label="Payment provider", details={
            "reference": source.reference, "settlement": confirmation.reference,
            "payment_type_id": confirmation.payment_type_id,
        },
    )
