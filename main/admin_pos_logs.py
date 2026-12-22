"""Read-only platform journal with shared filters for browsing and CSV export."""
import csv
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.contrib import admin
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponseBadRequest, StreamingHttpResponse
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import OrderMaster, POSAction

PAGE_SIZE = 25
EXPORT_BATCH = 100
SALT = "minty.platform.pos.logs"
MAX_ID = 2**63 - 1


class Filters(forms.Form):
    q = forms.CharField(required=False, max_length=64, label="Order or invoice")
    org = forms.CharField(required=False, max_length=180, label="Organisation")
    outlet = forms.CharField(required=False, max_length=150, label="Outlet")
    user = forms.CharField(required=False, max_length=150, label="User")
    action = forms.ChoiceField(required=False, choices=[("", "All actions"), *POSAction.Kind.choices])
    start = forms.DateField(required=False, label="From", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    end = forms.DateField(required=False, label="Through", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    mode = forms.ChoiceField(required=False, choices=[("", "All order types"), *OrderMaster.Mode.choices])
    status = forms.ChoiceField(required=False, choices=[("", "All statuses"), *OrderMaster.Status.choices])
    coupon = forms.CharField(required=False, max_length=24, label="Offer code")
    method = forms.CharField(required=False, max_length=80, label="Payment method")

    def clean(self):
        values = super().clean()
        if values.get("start") and values.get("end") and values["start"] > values["end"]:
            raise forms.ValidationError("The end date must be on or after the start date.")
        for key in ("start", "end"):
            if values.get(key) and not date(1000, 1, 2) <= values[key] < date.max:
                self.add_error(key, "Choose a valid date.")
        return values


def number(value):
    raw = value.removeprefix("#")
    if raw.isascii() and raw.isdecimal() and 0 < int(raw) <= MAX_ID:
        return int(raw)
    return None


def filtered(values):
    qs = POSAction.objects.all()
    for field, key in (("kind", "action"), ("status", "status"), ("mode", "mode"),
                       ("coupon", "coupon"), ("method", "method")):
        if values.get(key):
            qs = qs.filter(**{field: values[key]})
    for field, key in (("organisation", "org"), ("outlet", "outlet"), ("actor", "user")):
        value = values.get(key)
        if not value:
            continue
        if value.startswith("#") and number(value):
            qs = qs.filter(**{field + "_id": number(value)})
        elif field == "actor":
            qs = qs.filter(actor_label__icontains=value)
        elif field == "organisation":
            qs = qs.filter(Q(organisation__organisation_id=value) | Q(organisation__name__icontains=value))
        else:
            qs = qs.filter(Q(outlet__code=value) | Q(outlet__name__icontains=value))
    query = values.get("q")
    if query:
        try:
            qs = qs.filter(order_uuid=UUID(query))
        except ValueError:
            qs = qs.filter(order_number=number(query)) if number(query) else qs.filter(invoice=query)
    if values.get("start"):
        qs = qs.filter(occurred_at__gte=timezone.make_aware(datetime.combine(values["start"], time.min)))
    if values.get("end"):
        qs = qs.filter(occurred_at__lt=timezone.make_aware(datetime.combine(values["end"] + timedelta(days=1), time.min)))
    return qs.select_related("organisation", "outlet").defer(
        "organisation__address", "organisation__email", "organisation__phone_number",
        "organisation__pending_welcome_email", "organisation__website",
        "outlet__address", "outlet__email", "outlet__phone_number", "outlet__website",
    )


def seek(qs, stamp, pk, newer=False):
    if newer:
        return qs.filter(Q(occurred_at__gt=stamp) | Q(occurred_at=stamp, pk__gt=pk))
    return qs.filter(Q(occurred_at__lt=stamp) | Q(occurred_at=stamp, pk__lt=pk))


def page_of(qs, cursor, params):
    newer = False
    if cursor:
        if len(cursor) > 512:
            return None
        try:
            newer, raw, pk = signing.loads(cursor, salt=SALT)
            qs = seek(qs, datetime.fromisoformat(raw), pk, newer)
        except (signing.BadSignature, ValueError, TypeError):
            return None

    order = ("occurred_at", "pk") if newer else ("-occurred_at", "-pk")
    batch = list(qs.order_by(*order)[:PAGE_SIZE + 1])
    more = len(batch) > PAGE_SIZE
    rows = batch[:PAGE_SIZE]
    if newer:
        rows.reverse()

    def link(row, backwards):
        value = signing.dumps([backwards, row.occurred_at.isoformat(), row.pk], salt=SALT)
        return "?" + urlencode({**params, "cursor": value})

    previous = link(rows[0], True) if rows and (more if newer else cursor) else ""
    following = link(rows[-1], False) if rows and (cursor if newer else more) else ""
    return rows, previous, following


def safe_cell(value):
    # A quote around a CSV field does not stop spreadsheet formula evaluation.
    if isinstance(value, str) and (
        value.startswith(("\t", "\n", "\r"))
        or value.lstrip(" \t\n\r\v\f\ufeff").startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


class Echo:
    def write(self, value):
        return value


def csv_rows(qs, upper):
    writer = csv.writer(Echo())
    yield "\ufeff" + writer.writerow([
        "Event ID", "Time (ISO 8601)", "Action", "Source", "Organisation ID", "Organisation",
        "Outlet code", "Outlet", "User ID", "User", "Order UUID", "Order number", "Invoice",
        "Order status", "Order type", "Currency", "Subtotal", "Packaging", "Offer", "Discount",
        "GST", "Cess", "Total", "Paid at checkout", "Payment method", "Action amount",
        "Reference", "Details (JSON)", "Items (JSON)",
    ])
    # MySQL can buffer an entire iterator. Issue bounded keyset queries instead.
    if not upper:
        return
    base = qs.filter(pk__lte=upper).order_by("-occurred_at", "-pk")
    pending = base
    while True:
        batch = list(pending[:EXPORT_BATCH])
        for row in batch:
            values = [
                row.pk, timezone.localtime(row.occurred_at).isoformat(), row.get_kind_display(),
                "Historical" if row.imported else "Live", row.organisation.organisation_id,
                row.organisation.name, row.outlet.code, row.outlet.name, row.actor_id, row.actor_label,
                row.order_uuid, row.order_number, row.invoice, row.status, row.mode, row.currency,
                row.details.get("subtotal"), row.details.get("packaging"), row.coupon, row.discount,
                row.gst, row.cess, row.total, row.paid, row.method, row.amount, row.details.get("reference"),
                json.dumps(row.details, ensure_ascii=False), json.dumps(row.items, ensure_ascii=False),
            ]
            yield writer.writerow(map(safe_cell, values))
        if len(batch) < EXPORT_BATCH:
            break
        pending = seek(base, batch[-1].occurred_at, batch[-1].pk)


@require_http_methods(["GET", "HEAD", "POST"])
def pos_logs(request):
    if not admin.site.has_permission(request) or not request.user.is_superuser:
        raise PermissionDenied
    request.current_app = admin.site.name
    form = Filters(request.GET)
    valid = form.is_valid()
    params = {key: request.GET[key] for key in form.fields if request.GET.get(key)}
    qs = filtered(form.cleaned_data) if valid else POSAction.objects.none()
    if request.method == "POST":
        unexpected = set(request.GET) - form.fields.keys() - {"cursor"}
        repeated = any(len(request.GET.getlist(key)) > 1 for key in request.GET)
        if request.POST.get("export") != "csv" or not valid or unexpected or repeated:
            return HttpResponseBadRequest("Check your filters before exporting.")
        upper = POSAction.objects.order_by("-pk").values_list("pk", flat=True).first()
        response = StreamingHttpResponse(csv_rows(qs, upper), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="Minty_POS_' + timezone.localdate().isoformat() + '.csv"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response

    try:
        focus = UUID(form.cleaned_data.get("q", "")) if valid else None
    except ValueError:
        focus = None
    if not focus:
        qs = qs.defer("items")
    page = page_of(qs, request.GET.get("cursor", ""), params)
    if page is None:
        return HttpResponseBadRequest("Invalid page. Reopen POS Logs.")
    rows, previous, following = page
    for row in rows:
        row.order_link = "?" + urlencode({"q": row.order_uuid, "org": f"#{row.organisation_id}",
                                         "outlet": f"#{row.outlet_id}"})
        row.taxes = (row.gst or Decimal(0)) + (row.cess or Decimal(0))
        row.mode_label = dict(OrderMaster.Mode.choices).get(row.mode, "")
        row.extra = [(name.replace("_", " ").capitalize(), value) for name, value in row.details.items()
                     if value is not None and value != "" and name != "changed"]
    return TemplateResponse(request, "admin/pos_logs.html", {
        **admin.site.each_context(request), "title": "POS Logs", "zone": timezone.get_current_timezone_name(), "rows": rows, "form": form,
        "previous": previous, "following": following, "focus": focus, "filtered": bool(params),
        "more_filters": any(k in params for k in ("outlet", "user", "mode", "status", "method", "coupon")),
        "export_url": reverse("admin:pos_logs") + ("?" + urlencode(params) if params else ""),
    })
