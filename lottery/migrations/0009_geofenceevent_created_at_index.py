from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0008_bike_light_enabled"),
    ]

    operations = [
        migrations.AlterField(
            model_name="geofenceevent",
            name="created_at",
            field=models.DateTimeField(
                auto_now_add=True,
                db_index=True,
                verbose_name="Thời gian",
            ),
        ),
    ]
