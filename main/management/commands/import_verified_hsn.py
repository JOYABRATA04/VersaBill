"""Import administrator-reviewed classifications and dated rates from CSV."""
import csv
from datetime import date
from decimal import Decimal
import re
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from main.models import HsnSacMaster, HsnSacTaxRateMaster


class Command(BaseCommand):
    help = 'Import reviewed HSN/SAC rates (dry run unless --apply). Existing rate history is not overwritten.'

    def add_arguments(self, parser):
        parser.add_argument('csv_file')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        count = 0
        try:
            with transaction.atomic(), open(options['csv_file'], encoding='utf-8-sig', newline='') as f:
                reader = csv.DictReader(f)
                required = {'code', 'description', 'classification_type', 'tax_treatment', 'gst_rate', 'cess_rate', 'effective_from', 'effective_until', 'keywords', 'source'}
                if not required <= set(reader.fieldnames or []):
                    raise ValueError('Missing CSV columns: ' + ', '.join(sorted(required - set(reader.fieldnames or []))))
                for line, row in enumerate(reader, 2):
                    code = row['code'].strip()
                    if not re.fullmatch(r'\d{4}|\d{6}|\d{8}', code) or not row['source'].strip():
                        raise ValueError(f'Row {line}: invalid code or missing reviewed source')
                    kind = row['classification_type'].strip()
                    if kind not in ('goods', 'services'):
                        raise ValueError(f'Row {line}: invalid classification type')
                    classification, created = HsnSacMaster.objects.get_or_create(code=code, defaults={'description': row['description'].strip(), 'classification_type': kind, 'search_keywords': []})
                    if classification.classification_type != kind or not classification.is_active:
                        raise ValueError(f'Row {line}: existing classification is incompatible or inactive')
                    classification.search_keywords = list(dict.fromkeys([*(classification.search_keywords or []), *(x.strip() for x in row['keywords'].split('|') if x.strip())]))
                    classification.full_clean()
                    classification.save(update_fields=['search_keywords', 'updated_at'])
                    values = dict(tax_treatment=row['tax_treatment'].strip(), gst_rate=Decimal(row['gst_rate']), cess_rate=Decimal(row['cess_rate']), effective_until=date.fromisoformat(row['effective_until']) if row['effective_until'].strip() else None, is_active=True)
                    start = date.fromisoformat(row['effective_from'])
                    existing = HsnSacTaxRateMaster.objects.filter(hsn_sac=classification, effective_from=start).first()
                    if existing:
                        if any(getattr(existing, k) != v for k, v in values.items()):
                            raise ValueError(f'Row {line}: rate already exists with different values; review history in admin')
                    else:
                        rate = HsnSacTaxRateMaster(hsn_sac=classification, effective_from=start, **values)
                        rate.full_clean()
                        rate.save()
                    count += 1
                if not options['apply']:
                    transaction.set_rollback(True)
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f'{count} reviewed rows processed; ' + ('saved' if options['apply'] else 'dry run (no changes saved)')))
