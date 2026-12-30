import json
import uuid
from datetime import timedelta
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html
from django.conf import settings
from .models import (
    BankAccountConfig,
    Bike,
    Dryer,
    DryerPackage,
    DryerPaymentLog,
    Geofence,
    GeofenceEvent,
    PaymentLog,
    PowerSavingConfig,
)

MQTT_BROKER = "broker.emqx.io"
MQTT_PORT = 1883

def send_mqtt_command(bike_id, command, duration=0):
    """Hàm gửi MQTT an toàn, trả về (True, None) nếu thành công hoặc (False, Lỗi) nếu thất bại"""
    try:
        import paho.mqtt.publish as publish
        topic = f"bike/{bike_id}/control"
        payload = {"command": command}
        if duration > 0:
            payload["duration"] = duration

        publish.single(
            topic,
            payload=json.dumps(payload),
            hostname=MQTT_BROKER,
            port=MQTT_PORT
        )
        return True, None
    except Exception as e:
        return False, str(e)


@admin.register(Bike)
class BikeAdmin(admin.ModelAdmin):
    list_display = (
        'bike_id', 'name', 'status_badge', 'connection_status',
        'remaining_minutes_display',
        'daily_pin_remaining_display',
        'light_status', 'gps_location', 'is_active',
    )
    readonly_fields = ('last_seen_at', 'last_gps_at', 'last_qr_viewed_at', 'last_qr_ping_at', 'updated_at')
    actions = [
        'unlock_5_mins', 'unlock_30_mins', 'lock_bikes_now',
        'reset_daily_rental_time',
        'beep_find_bike', 'silence_find_bike',
        'turn_lights_on', 'turn_lights_off',
    ]

    def status_badge(self, obj):
        if not obj.is_active:
            return format_html(
                '<span style="color: gray; font-weight: bold;">{}</span>',
                "Bảo trì",
            )
        if obj.is_rented:
            return format_html(
                '<span style="color: green; font-weight: bold;">{}</span>',
                "Đang chạy",
            )
        return format_html(
            '<span style="color: #d9534f; font-weight: bold;">{}</span>',
            "Đang khóa (Rảnh)",
        )
    status_badge.short_description = "Trạng thái"

    @staticmethod
    def _format_elapsed_vi(seconds):
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds} giây trước"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes} phút trước"
        hours = minutes // 60
        if hours < 24:
            return f"{hours} giờ trước"
        days = hours // 24
        return f"{days} ngày trước"

    def connection_status(self, obj, now=None, power_cfg=None):
        if not obj.last_seen_at:
            return format_html(
                '<span style="color: #6c757d; font-weight: bold;">{}</span>',
                "⚪ Chưa kết nối",
            )
        current = now or timezone.now()
        cfg = power_cfg or getattr(self, "_cached_power_cfg", None) or PowerSavingConfig.get_active()
        elapsed = max(0, int((current - obj.last_seen_at).total_seconds()))
        local_seen = timezone.localtime(obj.last_seen_at)
        base_interval = max(
            int(cfg.idle_sync_interval or 30),
            int(cfg.rented_sync_interval or 15),
            30,
        )
        online_threshold = max(90, base_interval * 2 + 30)

        if elapsed <= online_threshold:
            return format_html(
                '<span style="color: #28a745; font-weight: bold;" title="Đồng bộ lúc {}">🟢 Online ({})</span>',
                local_seen.strftime("%H:%M:%S %d/%m"),
                self._format_elapsed_vi(elapsed),
            )

        sleep_sec, _ = cfg.compute_night_sleep_window(current)
        if sleep_sec > 0 and not obj.is_rented:
            return format_html(
                '<span style="color: #0d6efd; font-weight: bold;" title="Lần đồng bộ cuối: {}">🌙 Đang ngủ đêm ({})</span>',
                local_seen.strftime("%H:%M:%S %d/%m"),
                local_seen.strftime("%H:%M %d/%m"),
            )

        return format_html(
            '<span style="color: #dc3545; font-weight: bold;" title="Lần đồng bộ cuối: {}">🔴 Mất kết nối ({})</span>',
            local_seen.strftime("%H:%M:%S %d/%m"),
            self._format_elapsed_vi(elapsed),
        )
    connection_status.short_description = "Kết nối 4G"
    connection_status.admin_order_field = "last_seen_at"

    def remaining_minutes_display(self, obj):
        if obj.is_rented:
            return f"Còn {obj.remaining_minutes} phút"
        return "0 phút"
    remaining_minutes_display.short_description = "Thời gian còn lại"

    def daily_pin_remaining_display(self, obj):
        return f"Còn {obj.remaining_daily_minutes()} phút"
    daily_pin_remaining_display.short_description = "PIN còn lại hôm nay"

    def light_status(self, obj):
        label = "Đang bật" if obj.light_enabled else "Đang tắt"
        color = "green" if obj.light_enabled else "#d9534f"
        return format_html('<span style="color: {}; font-weight: bold;">{}</span>', color, label)
    light_status.short_description = "Đèn xe"

    def gps_location(self, obj):
        if obj.latitude is None or obj.longitude is None:
            return "Chưa có GPS"
        latitude = f"{obj.latitude:.6f}"
        longitude = f"{obj.longitude:.6f}"
        maps_url = f"https://www.google.com/maps?q={latitude},{longitude}"
        if obj.last_gps_at:
            local_gps_at = timezone.localtime(obj.last_gps_at)
            label = f"{latitude}, {longitude} ({local_gps_at:%d/%m %H:%M})"
        else:
            label = f"{latitude}, {longitude}"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', maps_url, label)
    gps_location.short_description = "Vị trí GPS"

    # --- CÁC NÚT BẤM ĐÃ BỌC BẮT LỖI AN TOÀN ---
    # Trong file admin.py, sửa lại các action của BikeAdmin như sau:

    def _activate_admin_fast_sync(self, bike_pk=None):
        """Tự bật nhịp đồng bộ nhanh (qr_boost) khi Admin mở trang quản lý xe."""
        now = timezone.now()
        cutoff = now - timedelta(seconds=30)
        qs = Bike.objects.filter(is_active=True)
        if bike_pk is not None:
            qs = qs.filter(pk=bike_pk)
        qs.filter(
            Q(last_qr_viewed_at__isnull=True) | Q(last_qr_viewed_at__lt=cutoff)
        ).update(last_qr_viewed_at=now)

    def changelist_view(self, request, extra_context=None):
        self._cached_power_cfg = PowerSavingConfig.get_active()
        if request.method == "GET":
            self._activate_admin_fast_sync()
        try:
            return super().changelist_view(request, extra_context=extra_context)
        finally:
            self._cached_power_cfg = None

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "GET" and object_id and str(object_id).isdigit():
            self._activate_admin_fast_sync(bike_pk=int(object_id))
        return super().changeform_view(
            request, object_id=object_id, form_url=form_url, extra_context=extra_context
        )

    def _queue_admin_unlock(self, request, queryset, seconds, label):
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                was_rented = bike.is_rented
                added_seconds = bike.add_rental_time(seconds)
                if added_seconds <= 0:
                    self.message_user(
                        request,
                        f"Xe {bike.bike_id} đã hết hạn mức PIN hôm nay.",
                        messages.WARNING,
                    )
                    continue
                if bike.pending_command == "UNLOCK":
                    bike.pending_duration += added_seconds
                else:
                    bike.pending_duration = added_seconds
                bike.pending_command = "UNLOCK"
                bike.pending_command_id = uuid.uuid4().hex
                auto_light = PowerSavingConfig.get_active().should_auto_enable_light()
                bike.light_enabled = (
                    bool(bike.light_enabled or auto_light) if was_rented else auto_light
                )
                bike.last_qr_viewed_at = None
                bike.save(update_fields=(
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                    "light_enabled",
                    "last_qr_viewed_at",
                ))
            self.message_user(
                request,
                f"Đã xếp lệnh mở khóa {label} cho xe {bike.bike_id}!",
                messages.SUCCESS,
            )

    @admin.action(description="🔓 Mở khóa / Cộng thêm 5 Phút (Cứu hộ)")
    def unlock_5_mins(self, request, queryset):
        self._queue_admin_unlock(request, queryset, 300, "5 phút")

    @admin.action(description="🔓 Mở khóa / Cộng thêm 30 Phút (Thu tiền mặt)")
    def unlock_30_mins(self, request, queryset):
        self._queue_admin_unlock(request, queryset, 1800, "30 phút")

    @admin.action(description="🔄 Reset hạn mức PIN về 90 phút hôm nay")
    def reset_daily_rental_time(self, request, queryset):
        from django.utils import timezone

        updated = queryset.update(
            daily_rental_date=timezone.localdate(),
            daily_rental_seconds=0,
        )
        self.message_user(
            request,
            f"Đã reset hạn mức PIN về 90 phút cho {updated} xe.",
            messages.SUCCESS,
        )

    @admin.action(description="🔒 KHÓA XE KHẨN CẤP NGAY LẬP TỨC")
    def lock_bikes_now(self, request, queryset):
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                bike.pending_command = "LOCK"
                bike.pending_duration = 0
                bike.pending_command_id = uuid.uuid4().hex
                bike.light_enabled = False
                bike.last_qr_viewed_at = timezone.now()
                bike.lock_immediately()
            self.message_user(request, f"Đã phát lệnh KHÓA KHẨN CẤP xe {bike.bike_id}!", messages.WARNING)

    @admin.action(description="🔊 Bật còi tìm xe trong bãi")
    def beep_find_bike(self, request, queryset):
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                if bike.pending_command in ("UNLOCK", "LOCK"):
                    self.message_user(
                        request,
                        f"Xe {bike.bike_id} đang có lệnh {bike.pending_command} chờ ESP32 xác nhận; vui lòng thử lại sau vài giây.",
                        messages.WARNING,
                    )
                    continue
                bike.pending_command = "FIND"
                bike.pending_duration = 0
                bike.pending_command_id = uuid.uuid4().hex
                bike.last_qr_viewed_at = timezone.now()
                bike.save(update_fields=(
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                    "last_qr_viewed_at",
                ))
            self.message_user(request, f"Đã phát lệnh còi xe {bike.bike_id}!", messages.INFO)

    @admin.action(description="🔇 Tắt còi tìm xe trong bãi")
    def silence_find_bike(self, request, queryset):
        updated = 0
        skipped = []
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                if bike.pending_command in ("UNLOCK", "LOCK"):
                    skipped.append(bike.bike_id)
                    continue
                bike.pending_command = "SILENCE"
                bike.pending_duration = 0
                bike.pending_command_id = uuid.uuid4().hex
                bike.last_qr_viewed_at = timezone.now()
                bike.save(update_fields=(
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                    "last_qr_viewed_at",
                ))
                updated += 1
        if updated:
            self.message_user(request, f"Đã xếp lệnh tắt còi cho {updated} xe.", messages.INFO)
        if skipped:
            self.message_user(
                request,
                f"Bỏ qua {', '.join(skipped)} vì đang có lệnh UNLOCK/LOCK chờ ESP32 xác nhận.",
                messages.WARNING,
            )

    @admin.action(description="💡 Bật đèn xe (GPIO5)")
    def turn_lights_on(self, request, queryset):
        updated = 0
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                bike.light_enabled = True
                bike.last_qr_viewed_at = timezone.now()
                if bike.pending_command in ("UNLOCK", "LOCK"):
                    bike.save(update_fields=("light_enabled", "last_qr_viewed_at"))
                else:
                    bike.pending_command = "LIGHT_ON"
                    bike.pending_duration = 0
                    bike.pending_command_id = uuid.uuid4().hex
                    bike.save(update_fields=(
                        "light_enabled",
                        "pending_command",
                        "pending_duration",
                        "pending_command_id",
                        "last_qr_viewed_at",
                    ))
                updated += 1
        self.message_user(request, f"Đã xếp lệnh bật đèn cho {updated} xe.", messages.SUCCESS)

    @admin.action(description="💡 Tắt đèn xe (GPIO5)")
    def turn_lights_off(self, request, queryset):
        updated = 0
        for bike_obj in queryset:
            with transaction.atomic():
                bike = Bike.objects.select_for_update().get(pk=bike_obj.pk)
                bike.light_enabled = False
                bike.last_qr_viewed_at = timezone.now()
                if bike.pending_command in ("UNLOCK", "LOCK"):
                    bike.save(update_fields=("light_enabled", "last_qr_viewed_at"))
                else:
                    bike.pending_command = "LIGHT_OFF"
                    bike.pending_duration = 0
                    bike.pending_command_id = uuid.uuid4().hex
                    bike.save(update_fields=(
                        "light_enabled",
                        "pending_command",
                        "pending_duration",
                        "pending_command_id",
                        "last_qr_viewed_at",
                    ))
                updated += 1
        self.message_user(request, f"Đã xếp lệnh tắt đèn cho {updated} xe.", messages.INFO)


@admin.register(PaymentLog)
class PaymentLogAdmin(admin.ModelAdmin):
    list_display = ('bike', 'amount', 'duration_sec', 'external_id', 'content', 'created_at')
    list_filter = ('bike', 'created_at')


@admin.register(Geofence)
class GeofenceAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "updated_at")
    fields = ("name", "polygon", "is_active", "updated_at")
    readonly_fields = ("updated_at",)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        extra_context = extra_context or {}
        extra_context["mapbox_access_token"] = settings.MAPBOX_ACCESS_TOKEN
        return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(GeofenceEvent)
class GeofenceEventAdmin(admin.ModelAdmin):
    list_display = ("bike", "is_inside", "latitude", "longitude", "created_at")
    list_filter = ("is_inside", "bike", "created_at")
    readonly_fields = ("bike", "latitude", "longitude", "is_inside", "created_at")


@admin.register(BankAccountConfig)
class BankAccountConfigAdmin(admin.ModelAdmin):
    list_display = ("bank_code", "account_no", "account_name", "acq_id", "is_active", "updated_at")
    list_filter = ("is_active", "bank_code")
    fields = ("bank_code", "account_no", "account_name", "is_active", "acq_id", "updated_at")
    readonly_fields = ("acq_id", "updated_at")


@admin.register(PowerSavingConfig)
class PowerSavingConfigAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "active_badge",
        "night_sleep_enabled",
        "sleep_start_time",
        "sleep_end_time",
        "wake_interval_minutes",
        "idle_sync_interval",
        "qr_boost_enabled",
        "parked_gps_interval_minutes",
        "auto_light_night_only",
        "updated_at",
    )
    list_filter = ("is_active", "night_sleep_enabled", "qr_boost_enabled", "auto_light_night_only")
    actions = ["apply_to_all_bikes", "disable_all_sleep_configs"]
    fieldsets = (
        (
            "Thông tin & Trạng thái áp dụng",
            {
                "fields": ("name", "is_active", "updated_at"),
            },
        ),
        (
            "1. Lịch ngủ đêm (Deep Sleep + CFUN=0)",
            {
                "fields": (
                    "night_sleep_enabled",
                    "sleep_start_time",
                    "sleep_end_time",
                    "wake_interval_minutes",
                ),
            },
        ),
        (
            "2. Chu kỳ đồng bộ ban ngày (Adaptive Polling theo QR)",
            {
                "fields": (
                    "idle_sync_interval",
                    "rented_sync_interval",
                    "qr_boost_enabled",
                    "qr_boost_sync_interval",
                    "qr_boost_duration_seconds",
                ),
            },
        ),
        (
            "3. GPS & Đèn xe tiết kiệm ắc quy",
            {
                "fields": (
                    "force_gps_when_locked",
                    "parked_gps_interval_minutes",
                    "auto_light_night_only",
                    "auto_light_start_time",
                    "auto_light_end_time",
                ),
            },
        ),
    )
    readonly_fields = ("updated_at",)

    @admin.display(description="Trạng thái áp dụng", ordering="is_active")
    def active_badge(self, obj):
        if obj.is_active:
            return format_html(
                '<span style="color: #155724; background: #d4edda; padding: 3px 8px; '
                'border-radius: 6px; font-weight: bold;">{}</span>',
                "✅ ĐANG ÁP DỤNG (Tất cả xe)",
            )
        return format_html(
            '<span style="color: #6c757d;">{}</span>',
            "Dự phòng",
        )

    @admin.action(description="✅ Áp dụng lịch ngủ này cho TẤT CẢ các xe")
    def apply_to_all_bikes(self, request, queryset):
        selected = list(queryset)
        if len(selected) != 1:
            self.message_user(
                request,
                "Vui lòng chỉ tích chọn đúng 1 cấu hình để áp dụng cho tất cả các xe.",
                messages.ERROR,
            )
            return
        config = selected[0]
        config.is_active = True
        config.save()
        bike_count = Bike.objects.count()
        wake_text = (
            "ngủ liền tới giờ mở cửa"
            if int(config.wake_interval_minutes or 0) == 0
            else f"thức kiểm tra mỗi {config.wake_interval_minutes} phút"
        )
        schedule_desc = (
            f"ngủ {config.sleep_start_time:%H:%M}–{config.sleep_end_time:%H:%M}, {wake_text}"
            if config.night_sleep_enabled
            else "tắt chế độ ngủ đêm"
        )
        self.message_user(
            request,
            f"Đã áp dụng '{config.name}' ({schedule_desc}) cho tất cả {bike_count} xe!",
            messages.SUCCESS,
        )

    @admin.action(description="⏹ Ngưng áp dụng lịch ngủ (tất cả xe hoạt động bình thường)")
    def disable_all_sleep_configs(self, request, queryset):
        PowerSavingConfig.objects.filter(is_active=True).update(is_active=False)
        self.message_user(
            request,
            "Đã ngưng áp dụng tất cả lịch ngủ đêm. Toàn bộ xe sẽ giữ trạng thái thức bình thường.",
            messages.WARNING,
        )


@admin.register(Dryer)
class DryerAdmin(admin.ModelAdmin):
    list_display = (
        "dryer_id",
        "name",
        "model_name",
        "status_badge",
        "connection_status",
        "remaining_minutes_display",
        "power_buffer_minutes",
        "qr_page_link",
        "is_active",
    )
    readonly_fields = ("last_seen_at", "last_qr_viewed_at", "updated_at")
    actions = [
        "power_on_test_5_mins",
        "power_on_30_mins",
        "power_on_60_mins",
        "power_off_now",
    ]

    @admin.display(description="Trạng thái")
    def status_badge(self, obj):
        if not obj.is_active:
            return format_html(
                '<span style="color: gray; font-weight: bold;">{}</span>',
                "Bảo trì",
            )
        if obj.is_powered:
            return format_html(
                '<span style="color: #198754; font-weight: bold;">{}</span>',
                "⚡ Đang cấp điện",
            )
        return format_html(
            '<span style="color: #0d6efd; font-weight: bold;">{}</span>',
            "Sẵn sàng",
        )

    @admin.display(description="Kết nối mạch", ordering="last_seen_at")
    def connection_status(self, obj):
        if not obj.last_seen_at:
            return format_html(
                '<span style="color: #6c757d; font-weight: bold;">{}</span>',
                "⚪ Chưa kết nối",
            )
        elapsed = max(0, int((timezone.now() - obj.last_seen_at).total_seconds()))
        local_seen = timezone.localtime(obj.last_seen_at)
        if elapsed <= 90:
            return format_html(
                '<span style="color: #28a745; font-weight: bold;" title="Đồng bộ lúc {}">🟢 Online ({})</span>',
                local_seen.strftime("%H:%M:%S %d/%m"),
                BikeAdmin._format_elapsed_vi(elapsed),
            )
        return format_html(
            '<span style="color: #dc3545; font-weight: bold;" title="Lần đồng bộ cuối: {}">🔴 Mất kết nối ({})</span>',
            local_seen.strftime("%H:%M:%S %d/%m"),
            BikeAdmin._format_elapsed_vi(elapsed),
        )

    @admin.display(description="Thời gian còn lại")
    def remaining_minutes_display(self, obj):
        if obj.is_powered:
            return f"Còn {obj.remaining_minutes} phút"
        return "0 phút"

    @admin.display(description="Trang QR khách")
    def qr_page_link(self, obj):
        return format_html(
            '<a href="/say/{}/" target="_blank" rel="noopener">🔗 /say/{}/</a>',
            obj.dryer_id,
            obj.dryer_id,
        )

    def _queue_power_on(self, request, queryset, minutes, label, include_buffer=True):
        for dryer_obj in queryset:
            with transaction.atomic():
                dryer = Dryer.objects.select_for_update().get(pk=dryer_obj.pk)
                added_seconds = dryer.add_power_time(
                    minutes * 60,
                    include_buffer=include_buffer,
                )
                if dryer.pending_command == "POWER_ON":
                    dryer.pending_duration += added_seconds
                else:
                    dryer.pending_duration = added_seconds
                dryer.pending_command = "POWER_ON"
                dryer.pending_command_id = uuid.uuid4().hex
                dryer.last_qr_viewed_at = None
                dryer.save(update_fields=(
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                    "last_qr_viewed_at",
                ))
            self.message_user(
                request,
                f"Đã xếp lệnh BẬT ĐIỆN {label} ({added_seconds // 60} phút) cho {dryer.dryer_id}!",
                messages.SUCCESS,
            )

    @admin.action(description="⚡ Bật điện test 5 phút")
    def power_on_test_5_mins(self, request, queryset):
        self._queue_power_on(request, queryset, 5, "test 5 phút", include_buffer=False)

    @admin.action(description="⚡ Bật điện 30 phút (+ đệm) — Thu tiền mặt")
    def power_on_30_mins(self, request, queryset):
        self._queue_power_on(request, queryset, 30, "30 phút", include_buffer=True)

    @admin.action(description="⚡ Bật điện 60 phút (+ đệm) — Thu tiền mặt")
    def power_on_60_mins(self, request, queryset):
        self._queue_power_on(request, queryset, 60, "60 phút", include_buffer=True)

    @admin.action(description="🛑 NGẮT ĐIỆN KHẨN CẤP NGAY LẬP TỨC")
    def power_off_now(self, request, queryset):
        for dryer_obj in queryset:
            with transaction.atomic():
                dryer = Dryer.objects.select_for_update().get(pk=dryer_obj.pk)
                dryer.pending_command = "POWER_OFF"
                dryer.pending_duration = 0
                dryer.pending_command_id = uuid.uuid4().hex
                dryer.last_qr_viewed_at = timezone.now()
                dryer.power_off_immediately()
                dryer.save(update_fields=(
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                    "last_qr_viewed_at",
                ))
            self.message_user(
                request,
                f"Đã phát lệnh NGẮT ĐIỆN KHẨN CẤP máy {dryer.dryer_id}!",
                messages.WARNING,
            )


@admin.register(DryerPackage)
class DryerPackageAdmin(admin.ModelAdmin):
    list_display = ("name", "duration_minutes", "price_display", "description", "sort_order", "is_active")
    list_editable = ("sort_order", "is_active")
    list_filter = ("is_active",)

    @admin.display(description="Giá tiền", ordering="price")
    def price_display(self, obj):
        return f"{obj.price:,}đ"


@admin.register(DryerPaymentLog)
class DryerPaymentLogAdmin(admin.ModelAdmin):
    list_display = ("dryer", "package", "amount", "duration_sec", "external_id", "content", "created_at")
    list_filter = ("dryer", "package", "created_at")
    readonly_fields = ("dryer", "package", "amount", "duration_sec", "external_id", "content", "created_at")