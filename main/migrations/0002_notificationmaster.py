# Generated manually for the dynamic workspace notification feed.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("main", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="NotificationMaster",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(max_length=160)),
                ("message", models.CharField(blank=True, max_length=300)),
                ("kind", models.CharField(choices=[("info", "Information"), ("success", "Success"), ("warning", "Warning")], default="info", max_length=12)),
                ("link", models.CharField(blank=True, max_length=300)),
                ("read_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("organisation", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="notifications", to="main.organisationmaster")),
                ("recipient", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="workspace_notifications", to=settings.AUTH_USER_MODEL)),
            ],
            options={"db_table": "notification_master", "ordering": ["-created_at"]},
        ),
    ]
