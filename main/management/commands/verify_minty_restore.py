"""Check restored billing invariants and sampled references without exposing records."""
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.models import Count, F, Sum

from main.models import InvoiceMaster, OrderMaster, OrganisationPrintSettingsMaster, OutletPrintSettingsMaster


class Command(BaseCommand):
    help = "Read-only verification for a restored Minty database and media bucket."

    def add_arguments(self, parser):
        parser.add_argument("--expect-database", required=True)
        parser.add_argument("--media-sample", type=int, default=20)

    def handle(self, *args, **options):
        if str(connection.settings_dict["NAME"]) != options["expect_database"]:
            raise CommandError("The configured database differs from the expected restore target.")
        size = options["media_sample"]
        if not 0 <= size <= 1000:
            raise CommandError("Media sample must contain 0 to 1000 objects per settings scope.")

        completed = OrderMaster.objects.filter(status=OrderMaster.Status.COMPLETED).exclude(checkout_fingerprint="")
        inconsistent = completed.annotate(
            paid=Sum("payments__amount", default=Decimal("0.00")),
        ).exclude(paid=F("total")).count()
        missing_invoice = completed.filter(invoice__isnull=True).count()
        outside_scope = InvoiceMaster.objects.exclude(
            order__organisation_id=F("sequence__organisation_id"),
        ).count()
        empty_snapshot = InvoiceMaster.objects.filter(order__in=completed, snapshot={}).count()

        sampled = unreadable = 0
        for model in (OrganisationPrintSettingsMaster, OutletPrintSettingsMaster):
            rows = model.objects.exclude(logo="").only("logo").order_by("-pk")[:size]
            for row in rows:
                if not row.logo:
                    continue
                sampled += 1
                try:
                    with row.logo.storage.open(row.logo.name, "rb") as image:
                        unreadable += not bool(image.read(1))
                except Exception:
                    unreadable += 1
        totals = completed.aggregate(orders=Count("pk"))
        self.stdout.write(
            f"Completed modern orders {totals['orders']}, payment mismatches {inconsistent}, "
            f"missing invoices {missing_invoice}, out-of-scope invoices {outside_scope}, "
            f"empty snapshots {empty_snapshot}, media checked {sampled}, unreadable {unreadable}."
        )
        if any((inconsistent, missing_invoice, outside_scope, empty_snapshot, unreadable)):
            raise CommandError("Restore verification found inconsistencies.")
