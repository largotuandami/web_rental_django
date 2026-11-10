from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0007_geofencing"),
    ]

    operations = [
        migrations.AddField(
            model_name="bike",
            name="light_enabled",
            field=models.BooleanField(default=False, verbose_name="Đèn xe đang bật"),
        ),
    ]
