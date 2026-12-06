from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("main", "0031_workspace_email_login")]

    operations = [
        migrations.AddField(
            model_name="subscriptionmaster",
            name="expiry_reminder_for",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
