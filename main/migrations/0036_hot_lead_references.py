from django.db import IntegrityError, migrations, models, transaction

from main.models import generate_hot_lead_reference


def backfill_references(apps, schema_editor):
    using = schema_editor.connection.alias
    leads = apps.get_model("main", "HotLeadMaster").objects.using(using)
    pending = leads.filter(reference__isnull=True).order_by("pk")
    while lead_ids := list(pending.values_list("pk", flat=True)[:500]):
        for lead_id in lead_ids:
            for attempt in range(5):
                reference = generate_hot_lead_reference()
                try:
                    with transaction.atomic(using=using):
                        pending.filter(pk=lead_id).update(reference=reference)
                except IntegrityError:
                    if attempt == 4 or not leads.filter(reference=reference).exists():
                        raise
                else:
                    break


class Migration(migrations.Migration):
    dependencies = [("main", "0035_hot_leads")]

    operations = [
        migrations.AddField(
            model_name="hotleadmaster",
            name="reference",
            field=models.CharField(editable=False, max_length=9, null=True, unique=True),
        ),
        migrations.RunPython(backfill_references, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="hotleadmaster",
            name="reference",
            field=models.CharField(
                default=generate_hot_lead_reference, editable=False, max_length=9, unique=True,
            ),
        ),
    ]
