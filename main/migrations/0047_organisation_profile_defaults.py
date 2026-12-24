from django.db import migrations, models

CATEGORY = "Café / Restaurant"


def backfill(apps, schema_editor):
    organisations = apps.get_model("main", "OrganisationMaster").objects
    organisations.exclude(business_category=CATEGORY).update(business_category=CATEGORY)
    owners = apps.get_model("main", "OrganisationMembershipMaster").objects.filter(
        role__code="owner", organisation__email="",
    ).values_list("organisation_id", "user__login_email")
    for organisation_id, email in owners.iterator():
        if email:
            organisations.filter(pk=organisation_id, email="").update(email=email)


class Migration(migrations.Migration):
    dependencies = [("main", "0046_subscription_expired_email_and_reminders")]

    operations = [
        migrations.AlterField(
            model_name="organisationmaster",
            name="business_category",
            field=models.CharField(blank=True, default=CATEGORY, max_length=80),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
