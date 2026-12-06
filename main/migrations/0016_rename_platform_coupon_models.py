
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("main", "0015_alter_couponmaster_discount_percent_and_more"),
    ]

    operations = [
        migrations.RenameModel(
            old_name="CouponMaster",
            new_name="PlatformCouponMaster",
        ),
        migrations.RenameModel(
            old_name="CouponRedemptionMaster",
            new_name="PlatformCouponRedemptionMaster",
        ),
    ]
