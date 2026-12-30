from django.db import migrations


def seed_default_dryer_and_packages(apps, schema_editor):
    Dryer = apps.get_model("lottery", "Dryer")
    DryerPackage = apps.get_model("lottery", "DryerPackage")

    Dryer.objects.get_or_create(
        dryer_id="DRYER_01",
        defaults={
            "name": "Máy sấy Toshiba TD-80SEV #01",
            "model_name": "Toshiba TD-80SEV (7kg · Thông hơi)",
            "is_active": True,
            "power_buffer_minutes": 3,
        },
    )

    if not DryerPackage.objects.exists():
        DryerPackage.objects.bulk_create([
            DryerPackage(
                name="Sấy nhanh 30 phút",
                duration_minutes=30,
                price=15000,
                description="Phù hợp đồ ít, đồ mỏng hoặc chế độ Sấy nhanh 20–30 phút",
                sort_order=1,
                is_active=True,
            ),
            DryerPackage(
                name="Sấy tiêu chuẩn 60 phút",
                duration_minutes=60,
                price=25000,
                description="Phù hợp 1 mẻ đồ hằng ngày (Cotton / Sợi tổng hợp / Hỗn hợp)",
                sort_order=2,
                is_active=True,
            ),
            DryerPackage(
                name="Sấy đồ dày 90 phút",
                duration_minutes=90,
                price=35000,
                description="Phù hợp quần Jeans, chăn mỏng hoặc mẻ đồ đầy 7kg",
                sort_order=3,
                is_active=True,
            ),
        ])


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0018_dryer_models"),
    ]

    operations = [
        migrations.RunPython(
            seed_default_dryer_and_packages,
            migrations.RunPython.noop,
        ),
    ]
