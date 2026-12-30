from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('lottery', '0016_bike_last_seen_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='bike',
            name='last_qr_ping_at',
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name='Lần cuối nháy đèn thông báo QR',
            ),
        ),
    ]
