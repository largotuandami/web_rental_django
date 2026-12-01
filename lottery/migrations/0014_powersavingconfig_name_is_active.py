from django.db import migrations, models


def activate_latest_power_saving_config(apps, schema_editor):
    PowerSavingConfig = apps.get_model("lottery", "PowerSavingConfig")
    latest = PowerSavingConfig.objects.order_by("-updated_at", "-id").first()
    if latest is not None:
        PowerSavingConfig.objects.exclude(pk=latest.pk).update(is_active=False)
        latest.is_active = True
        latest.save(update_fields=("is_active",))


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0013_powersavingconfig"),
    ]

    operations = [
        migrations.AddField(
            model_name="powersavingconfig",
            name="name",
            field=models.CharField(
                default="Lịch mặc định",
                help_text="VD: Ngày thường (23h–6h), Trời mưa / Nghỉ lễ, Test ngủ nhanh...",
                max_length=100,
                verbose_name="Tên cấu hình / kịch bản",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="is_active",
            field=models.BooleanField(
                default=False,
                help_text="Tích chọn để áp dụng lịch này cho toàn bộ xe. Hệ thống chỉ áp dụng 1 cấu hình tại một thời điểm.",
                verbose_name="Đang áp dụng cho tất cả xe",
            ),
        ),
        migrations.AlterModelOptions(
            name="powersavingconfig",
            options={
                "ordering": ("-is_active", "-updated_at", "-id"),
                "verbose_name": "Cấu hình tiết kiệm ắc quy & Lịch ngủ đêm",
                "verbose_name_plural": "Cấu hình tiết kiệm ắc quy & Lịch ngủ đêm",
            },
        ),
        migrations.RunPython(
            activate_latest_power_saving_config,
            migrations.RunPython.noop,
        ),
    ]
