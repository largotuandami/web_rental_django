import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0010_bike_daily_rental_usage"),
    ]

    operations = [
        migrations.AddField(
            model_name="bike",
            name="pending_command_id",
            field=models.CharField(
                blank=True,
                default="",
                max_length=64,
                verbose_name="ID lệnh chờ",
            ),
        ),
        migrations.AddField(
            model_name="paymentlog",
            name="external_id",
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=191,
                null=True,
                unique=True,
                verbose_name="Mã giao dịch ngân hàng",
            ),
        ),
    ]
