from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0009_geofenceevent_created_at_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="bike",
            name="daily_rental_date",
            field=models.DateField(
                blank=True,
                null=True,
                verbose_name="Ngày cấp thời gian gần nhất",
            ),
        ),
        migrations.AddField(
            model_name="bike",
            name="daily_rental_seconds",
            field=models.PositiveIntegerField(
                default=0,
                verbose_name="Thời gian đã cấp trong ngày (Giây)",
            ),
        ),
    ]
