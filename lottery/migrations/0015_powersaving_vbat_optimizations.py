import datetime
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("lottery", "0014_powersavingconfig_name_is_active"),
    ]

    operations = [
        migrations.AddField(
            model_name="bike",
            name="last_qr_viewed_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="Lần cuối khách mở trang QR",
            ),
        ),
        migrations.AlterField(
            model_name="powersavingconfig",
            name="wake_interval_minutes",
            field=models.PositiveSmallIntegerField(
                default=120,
                help_text="0 = ngủ liền mạch tới sát giờ mở cửa (tiết kiệm tối đa). Hoặc nhập 1–480 phút (khuyến nghị 120–180 phút để giảm số lần bật 4G trong đêm).",
                verbose_name="Chu kỳ thức kiểm tra khi ngủ đêm (phút)",
            ),
        ),
        migrations.AlterField(
            model_name="powersavingconfig",
            name="idle_sync_interval",
            field=models.PositiveSmallIntegerField(
                default=30,
                help_text="Ban ngày khi vắng khách (5–180 giây; khuyến nghị 30–60 giây để modem kịp vào DTR sleep, kết hợp bật Tăng tốc khi mở QR bên dưới).",
                verbose_name="Chu kỳ đồng bộ khi xe đang khóa (giây)",
            ),
        ),
        migrations.AlterField(
            model_name="powersavingconfig",
            name="rented_sync_interval",
            field=models.PositiveSmallIntegerField(
                default=15,
                help_text="Khi khách đang chạy xe (5–60 giây; khuyến nghị 15 giây để kiểm tra Geofence và gia hạn).",
                verbose_name="Chu kỳ đồng bộ khi xe đang thuê (giây)",
            ),
        ),
        migrations.AlterField(
            model_name="powersavingconfig",
            name="force_gps_when_locked",
            field=models.BooleanField(
                default=False,
                help_text="Mặc định TẮT để tiết kiệm ắc quy. Chỉ bật khi cần theo dõi xe đậu ngoài bãi liên tục.",
                verbose_name="Luôn bật GPS cả khi xe đang khóa",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="qr_boost_enabled",
            field=models.BooleanField(
                default=True,
                help_text="Ngay khi có khách mở trang quét QR, tự rút chu kỳ đồng bộ xuống nhanh để mở xe tức thì; hết thời gian chờ tự giãn về chu kỳ chờ.",
                verbose_name="Tăng tốc đồng bộ khi khách mở trang QR",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="qr_boost_sync_interval",
            field=models.PositiveSmallIntegerField(
                default=6,
                help_text="Khuyến nghị 5–8 giây (chỉ áp dụng tạm thời vài phút sau khi khách mở trang QR).",
                verbose_name="Chu kỳ đồng bộ nhanh khi có khách quét QR (giây)",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="qr_boost_duration_seconds",
            field=models.PositiveSmallIntegerField(
                default=240,
                help_text="Khuyến nghị 180–300 giây (3–5 phút) đủ thời gian khách chuyển khoản.",
                verbose_name="Thời gian giữ nhịp nhanh sau khi mở QR (giây)",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="parked_gps_interval_minutes",
            field=models.PositiveSmallIntegerField(
                default=0,
                help_text="0 = TẮT kiểm tra GPS định kỳ khi xe đang khóa (tiết kiệm ắc quy tối đa). Nhập >0 (VD: 120) để bật GPS tối đa 2 phút sau mỗi X phút.",
                verbose_name="Chu kỳ bật GPS kiểm tra xe đậu ban ngày (phút)",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="auto_light_night_only",
            field=models.BooleanField(
                default=True,
                help_text="Ban ngày khi mở khóa chỉ bật khóa nguồn xe (Relay 1), tắt đèn (Relay 2) để tiết kiệm ắc quy. Admin vẫn có thể bật/tắt đèn thủ công.",
                verbose_name="Chỉ tự bật đèn xe vào buổi tối",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="auto_light_start_time",
            field=models.TimeField(
                default=datetime.time(17, 30),
                help_text="Theo giờ Việt Nam (VD: 17:30).",
                verbose_name="Giờ bắt đầu tự bật đèn (tối)",
            ),
        ),
        migrations.AddField(
            model_name="powersavingconfig",
            name="auto_light_end_time",
            field=models.TimeField(
                default=datetime.time(6, 0),
                help_text="Theo giờ Việt Nam (VD: 06:00).",
                verbose_name="Giờ tắt tự bật đèn (sáng)",
            ),
        ),
    ]
