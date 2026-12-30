from django.db import OperationalError, ProgrammingError, models, transaction
from django.utils import timezone
from datetime import time, timedelta
import hashlib

DAILY_RENTAL_LIMIT_SECONDS = 90 * 60

VIETQR_BANK_BINS = {
    "TPB": ("TPBank", 970423),
    "VCB": ("Vietcombank", 970436),
    "MB": ("MB Bank", 970422),
    "TCB": ("Techcombank", 970407),
    "BIDV": ("BIDV", 970418),
    "ICB": ("VietinBank", 970415),
    "ACB": ("ACB", 970416),
    "VPB": ("VPBank", 970432),
    "VBA": ("Agribank", 970405),
    "STB": ("Sacombank", 970403),
    "VIB": ("VIB", 970441),
    "HDB": ("HDBank", 970437),
    "OCB": ("OCB", 970448),
    "SHB": ("SHB", 970443),
    "MSB": ("MSB", 970426),
    "EIB": ("Eximbank", 970431),
    "LPB": ("LPBank", 970449),
    "SCB": ("SCB", 970429),
    "CAKE": ("CAKE by VPBank", 546034),
    "UBANK": ("Ubank by VPBank", 546035),
    "TIMO": ("Timo", 963388),
}

VIETQR_BANK_CHOICES = [
    (code, f"{name} ({code} - {bin_code})")
    for code, (name, bin_code) in VIETQR_BANK_BINS.items()
]


class Bike(models.Model):
    bike_id = models.CharField("Mã xe (VD: BIKE_01)", max_length=20, unique=True)
    name = models.CharField("Tên hiển thị", max_length=50, default="Xe điện ven hồ 01")
    is_active = models.BooleanField("Cho phép hoạt động", default=True)
    rental_end_time = models.DateTimeField("Thời điểm hết giờ", null=True, blank=True)
    battery_volts = models.FloatField("Điện áp bình (V)", default=24)
    updated_at = models.DateTimeField(auto_now=True)
    # ---> THÊM 2 DÒNG NÀY ĐỂ HÀNG ĐỢI LỆNH CHO ESP32 LẤY VỀ <---
    pending_command = models.CharField("Lệnh chờ", max_length=20, blank=True, default="")
    pending_duration = models.IntegerField("Thời gian chờ (Giây)", default=0)
    pending_command_id = models.CharField("ID lệnh chờ", max_length=64, blank=True, default="")
    daily_rental_date = models.DateField("Ngày cấp thời gian gần nhất", null=True, blank=True)
    daily_rental_seconds = models.PositiveIntegerField("Thời gian đã cấp trong ngày (Giây)", default=0)
    light_enabled = models.BooleanField("Đèn xe đang bật", default=False)
    latitude = models.DecimalField("Vĩ độ GPS", max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField("Kinh độ GPS", max_digits=9, decimal_places=6, null=True, blank=True)
    geofence_inside = models.BooleanField("Trong vùng địa lý", default=True)
    last_gps_at = models.DateTimeField("Lần GPS cuối", null=True, blank=True)
    last_seen_at = models.DateTimeField("Lần ESP32 kết nối cuối", null=True, blank=True)
    last_qr_viewed_at = models.DateTimeField(
        "Lần cuối khách mở trang QR",
        null=True,
        blank=True,
    )
    last_qr_ping_at = models.DateTimeField(
        "Lần cuối nháy đèn thông báo QR",
        null=True,
        blank=True,
    )

    @property
    def is_rented(self):
        """Kiểm tra xe hiện tại có đang trong thời gian thuê hay không"""
        if self.rental_end_time and self.rental_end_time > timezone.now():
            return True
        return False

    @property
    def remaining_minutes(self):
        """Số phút thuê còn lại"""
        if self.is_rented:
            diff = self.rental_end_time - timezone.now()
            return max(1, int(diff.total_seconds() // 60))
        return 0

    def add_rental_time(self, seconds):
        """Cộng thời gian thuê nhưng không vượt quá 90 phút mỗi ngày."""
        now = timezone.now()
        today = timezone.localdate()
        if self.daily_rental_date != today:
            self.daily_rental_date = today
            self.daily_rental_seconds = 0

        available_seconds = self.remaining_daily_seconds()
        added_seconds = min(max(0, int(seconds)), available_seconds)
        if added_seconds <= 0:
            return 0

        if self.rental_end_time and self.rental_end_time > now:
            self.rental_end_time += timedelta(seconds=added_seconds)
        else:
            self.rental_end_time = now + timedelta(seconds=added_seconds)
        self.daily_rental_seconds += added_seconds
        self.save(update_fields=(
            "daily_rental_date",
            "daily_rental_seconds",
            "rental_end_time",
            "updated_at",
        ))
        return added_seconds

    def remaining_daily_seconds(self):
        """Số giây còn có thể cấp trong ngày hiện tại."""
        if self.daily_rental_date != timezone.localdate():
            return DAILY_RENTAL_LIMIT_SECONDS
        return max(0, DAILY_RENTAL_LIMIT_SECONDS - self.daily_rental_seconds)

    def remaining_daily_minutes(self):
        return self.remaining_daily_seconds() // 60

    def lock_immediately(self):
        """Khóa xe ngay lập tức"""
        self.rental_end_time = timezone.now()
        self.save()

    def __str__(self):
        status = f"Đang chạy ({self.remaining_minutes}p)" if self.is_rented else "Đang rảnh"
        return f"{self.bike_id} - {status}"


class PaymentLog(models.Model):
    bike = models.ForeignKey(Bike, on_delete=models.CASCADE, related_name="payments")
    amount = models.IntegerField("Số tiền (VNĐ)")
    duration_sec = models.IntegerField("Thời gian cấp (Giây)")
    content = models.CharField("Nội dung CK", max_length=255)
    external_id = models.CharField(
        "Mã giao dịch ngân hàng",
        max_length=191,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
    )
    created_at = models.DateTimeField("Thời gian", auto_now_add=True)

    def __str__(self):
        local_created = timezone.localtime(self.created_at)
        return f"{self.bike.bike_id} - {self.amount}đ ({local_created.strftime('%H:%M %d/%m')})"


class Geofence(models.Model):
    name = models.CharField("Tên khu vực", max_length=100, default="Khu vực hồ")
    polygon = models.JSONField(
        "Đa giác (latitude, longitude)",
        default=list,
        help_text="Danh sách điểm theo thứ tự quanh khu vực.",
    )
    is_active = models.BooleanField("Kích hoạt", default=True)
    updated_at = models.DateTimeField("Cập nhật lúc", auto_now=True)

    def __str__(self):
        return self.name


class GeofenceEvent(models.Model):
    bike = models.ForeignKey(Bike, on_delete=models.CASCADE, related_name="geofence_events")
    latitude = models.DecimalField("Vĩ độ", max_digits=9, decimal_places=6)
    longitude = models.DecimalField("Kinh độ", max_digits=9, decimal_places=6)
    is_inside = models.BooleanField("Trong vùng")
    created_at = models.DateTimeField("Thời gian", auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        state = "Trong vùng" if self.is_inside else "Ngoài vùng"
        local_created = timezone.localtime(self.created_at)
        return f"{self.bike.bike_id} - {state} ({local_created:%d/%m %H:%M})"


class BankAccountConfig(models.Model):
    bank_code = models.CharField(
        "Ngân hàng",
        max_length=20,
        choices=VIETQR_BANK_CHOICES,
        default="TPB",
    )
    acq_id = models.PositiveIntegerField(
        "Mã BIN NAPAS",
        default=970423,
        help_text="Tự động cập nhật theo ngân hàng đã chọn.",
    )
    account_no = models.CharField("Số tài khoản", max_length=40, default="37312101986")
    account_name = models.CharField(
        "Tên chủ tài khoản (không dấu)",
        max_length=100,
        default="DO NGOC TUAN",
    )
    is_active = models.BooleanField("Đang sử dụng", default=True)
    updated_at = models.DateTimeField("Cập nhật lúc", auto_now=True)

    class Meta:
        verbose_name = "Tài khoản ngân hàng nhận tiền"
        verbose_name_plural = "Tài khoản ngân hàng nhận tiền"
        ordering = ("-is_active", "-updated_at", "-id")

    def save(self, *args, **kwargs):
        self.account_no = (self.account_no or "").strip()
        self.account_name = (self.account_name or "").strip().upper()
        if self.bank_code in VIETQR_BANK_BINS:
            self.acq_id = VIETQR_BANK_BINS[self.bank_code][1]
        super().save(*args, **kwargs)
        if self.is_active:
            BankAccountConfig.objects.exclude(pk=self.pk).filter(is_active=True).update(
                is_active=False
            )

    def qr_version(self):
        raw = f"{self.bank_code}|{self.acq_id}|{self.account_no}|{self.account_name}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]

    @classmethod
    def get_active(cls):
        try:
            config = cls.objects.filter(is_active=True).order_by("-updated_at", "-id").first()
            if config is None:
                config = cls.objects.order_by("-updated_at", "-id").first()
        except (OperationalError, ProgrammingError):
            config = None
        if config is None:
            return cls(
                bank_code="TPB",
                acq_id=970423,
                account_no="37312101986",
                account_name="DO NGOC TUAN",
                is_active=True,
            )
        return config

    def __str__(self):
        status = "Đang dùng" if self.is_active else "Dự phòng"
        return f"{self.bank_code} - {self.account_no} ({self.account_name}) [{status}]"


class PowerSavingConfig(models.Model):
    name = models.CharField(
        "Tên cấu hình / kịch bản",
        max_length=100,
        default="Lịch mặc định",
        help_text="VD: Ngày thường (23h–6h), Trời mưa / Nghỉ lễ, Test ngủ nhanh...",
    )
    is_active = models.BooleanField(
        "Đang áp dụng cho tất cả xe",
        default=False,
        help_text="Tích chọn để áp dụng lịch này cho toàn bộ xe. Hệ thống chỉ áp dụng 1 cấu hình tại một thời điểm.",
    )
    night_sleep_enabled = models.BooleanField(
        "Bật chế độ ngủ đêm",
        default=True,
        help_text="Tắt nguồn 4G và đưa ESP32 vào Deep Sleep trong khung giờ ngủ đêm khi xe đang khóa.",
    )
    sleep_start_time = models.TimeField(
        "Giờ bắt đầu ngủ đêm",
        default=time(23, 0),
        help_text="Theo giờ Việt Nam (VD: 23:00).",
    )
    sleep_end_time = models.TimeField(
        "Giờ thức dậy (mở cửa)",
        default=time(6, 0),
        help_text="Theo giờ Việt Nam (VD: 06:00 sáng hôm sau).",
    )
    wake_interval_minutes = models.PositiveSmallIntegerField(
        "Chu kỳ thức kiểm tra khi ngủ đêm (phút)",
        default=120,
        help_text="0 = ngủ liền mạch tới sát giờ mở cửa (tiết kiệm tối đa). Hoặc nhập 1–480 phút (khuyến nghị 120–180 phút để giảm số lần bật 4G trong đêm).",
    )
    idle_sync_interval = models.PositiveSmallIntegerField(
        "Chu kỳ đồng bộ khi xe đang khóa (giây)",
        default=30,
        help_text="Ban ngày khi vắng khách (5–180 giây; khuyến nghị 30–60 giây để modem kịp vào DTR sleep, kết hợp bật Tăng tốc khi mở QR bên dưới).",
    )
    rented_sync_interval = models.PositiveSmallIntegerField(
        "Chu kỳ đồng bộ khi xe đang thuê (giây)",
        default=15,
        help_text="Khi khách đang chạy xe (5–60 giây; khuyến nghị 15 giây để kiểm tra Geofence và gia hạn).",
    )
    qr_boost_enabled = models.BooleanField(
        "Tăng tốc đồng bộ khi khách mở trang QR",
        default=True,
        help_text="Ngay khi có khách mở trang quét QR, tự rút chu kỳ đồng bộ xuống nhanh để mở xe tức thì; hết thời gian chờ tự giãn về chu kỳ chờ.",
    )
    qr_boost_sync_interval = models.PositiveSmallIntegerField(
        "Chu kỳ đồng bộ nhanh khi có khách quét QR (giây)",
        default=6,
        help_text="Khuyến nghị 5–8 giây (chỉ áp dụng tạm thời vài phút sau khi khách mở trang QR).",
    )
    qr_boost_duration_seconds = models.PositiveSmallIntegerField(
        "Thời gian giữ nhịp nhanh sau khi mở QR (giây)",
        default=240,
        help_text="Khuyến nghị 180–300 giây (3–5 phút) đủ thời gian khách chuyển khoản.",
    )
    force_gps_when_locked = models.BooleanField(
        "Luôn bật GPS cả khi xe đang khóa",
        default=False,
        help_text="Mặc định TẮT để tiết kiệm ắc quy. Chỉ bật khi cần theo dõi xe đậu ngoài bãi liên tục.",
    )
    parked_gps_interval_minutes = models.PositiveSmallIntegerField(
        "Chu kỳ bật GPS kiểm tra xe đậu ban ngày (phút)",
        default=0,
        help_text="0 = TẮT kiểm tra GPS định kỳ khi xe đang khóa (tiết kiệm ắc quy tối đa). Nhập >0 (VD: 120) để bật GPS tối đa 2 phút sau mỗi X phút.",
    )
    auto_light_night_only = models.BooleanField(
        "Chỉ tự bật đèn xe vào buổi tối",
        default=True,
        help_text="Ban ngày khi mở khóa chỉ bật khóa nguồn xe (Relay 1), tắt đèn (Relay 2) để tiết kiệm ắc quy. Admin vẫn có thể bật/tắt đèn thủ công.",
    )
    auto_light_start_time = models.TimeField(
        "Giờ bắt đầu tự bật đèn (tối)",
        default=time(17, 30),
        help_text="Theo giờ Việt Nam (VD: 17:30).",
    )
    auto_light_end_time = models.TimeField(
        "Giờ tắt tự bật đèn (sáng)",
        default=time(6, 0),
        help_text="Theo giờ Việt Nam (VD: 06:00).",
    )
    updated_at = models.DateTimeField("Cập nhật lúc", auto_now=True)

    class Meta:
        verbose_name = "Cấu hình tiết kiệm ắc quy & Lịch ngủ đêm"
        verbose_name_plural = "Cấu hình tiết kiệm ắc quy & Lịch ngủ đêm"
        ordering = ("-is_active", "-updated_at", "-id")

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip() or "Lịch mặc định"
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.is_active:
                PowerSavingConfig.objects.exclude(pk=self.pk).filter(
                    is_active=True
                ).update(is_active=False)

    def compute_night_sleep_window(self, now=None):
        """Trả về (sleep_seconds, wake_epoch) cho lịch ngủ đêm hiện tại."""
        if not self.night_sleep_enabled:
            return 0, 0
        start = self.sleep_start_time
        end = self.sleep_end_time
        if start == end:
            return 0, 0

        local_now = timezone.localtime(now or timezone.now())
        now_time = local_now.time().replace(microsecond=0)

        if start > end:
            if now_time >= start:
                wake_dt = local_now.replace(
                    hour=end.hour, minute=end.minute, second=end.second, microsecond=0
                ) + timedelta(days=1)
            elif now_time < end:
                wake_dt = local_now.replace(
                    hour=end.hour, minute=end.minute, second=end.second, microsecond=0
                )
            else:
                return 0, 0
        else:
            if start <= now_time < end:
                wake_dt = local_now.replace(
                    hour=end.hour, minute=end.minute, second=end.second, microsecond=0
                )
            else:
                return 0, 0

        seconds_until_open = int((wake_dt - local_now).total_seconds())
        if seconds_until_open < 60:
            return 0, 0

        wake_epoch = int(wake_dt.timestamp())
        interval_min = int(self.wake_interval_minutes or 0)
        if interval_min <= 0:
            # Ngủ liền mạch tới sát giờ mở cửa (tối đa 12 giờ/chặng).
            max_sleep = 43200
        else:
            max_sleep = max(60, min(interval_min * 60, 43200))
        return min(seconds_until_open, max_sleep), wake_epoch

    def compute_night_sleep_seconds(self, now=None):
        return self.compute_night_sleep_window(now)[0]

    def is_qr_boost_active(self, last_qr_viewed_at=None, now=None):
        if not self.qr_boost_enabled or last_qr_viewed_at is None:
            return False
        current = now or timezone.now()
        elapsed = (current - last_qr_viewed_at).total_seconds()
        boost_window = max(30, min(int(self.qr_boost_duration_seconds or 0), 900))
        return 0 <= elapsed <= boost_window

    def compute_sync_interval(self, is_rented, last_qr_viewed_at=None, now=None):
        if is_rented:
            return max(5, min(int(self.rented_sync_interval), 60))
        if self.is_qr_boost_active(last_qr_viewed_at, now=now):
            return max(5, min(int(self.qr_boost_sync_interval), 30))
        return max(5, min(int(self.idle_sync_interval), 180))

    def should_auto_enable_light(self, now=None):
        if not self.auto_light_night_only:
            return True
        start = self.auto_light_start_time
        end = self.auto_light_end_time
        if start == end:
            return True
        now_time = timezone.localtime(now or timezone.now()).time().replace(microsecond=0)
        if start > end:
            return now_time >= start or now_time < end
        return start <= now_time < end

    @classmethod
    def get_active(cls):
        try:
            config = cls.objects.filter(is_active=True).order_by("-updated_at", "-id").first()
        except (OperationalError, ProgrammingError):
            config = None
        if config is None:
            return cls(
                name="Không áp dụng lịch ngủ",
                is_active=False,
                night_sleep_enabled=False,
            )
        return config

    def __str__(self):
        active_label = "Đang áp dụng" if self.is_active else "Dự phòng"
        state = (
            f"Ngủ đêm {self.sleep_start_time:%H:%M}–{self.sleep_end_time:%H:%M}"
            if self.night_sleep_enabled
            else "Tắt ngủ đêm"
        )
        return f"{self.name} [{active_label}] | {state}"


class Dryer(models.Model):
    dryer_id = models.CharField("Mã máy (VD: DRYER_01)", max_length=20, unique=True)
    name = models.CharField(
        "Tên hiển thị",
        max_length=80,
        default="Máy sấy Toshiba TD-80SEV #01",
    )
    model_name = models.CharField(
        "Model máy sấy",
        max_length=80,
        default="Toshiba TD-80SEV (7kg · Thông hơi)",
    )
    location_note = models.CharField(
        "Vị trí đặt máy",
        max_length=120,
        blank=True,
        default="",
    )
    is_active = models.BooleanField("Cho phép hoạt động", default=True)
    power_end_time = models.DateTimeField("Thời điểm tự ngắt điện", null=True, blank=True)
    power_buffer_minutes = models.PositiveSmallIntegerField(
        "Phút đệm mở điện",
        default=3,
        help_text="Cộng thêm khi bắt đầu lượt sấy mới để khách kịp cho đồ, xoay núm chọn chế độ và bấm Start.",
    )
    pending_command = models.CharField("Lệnh chờ", max_length=20, blank=True, default="")
    pending_duration = models.IntegerField("Thời gian chờ (Giây)", default=0)
    pending_command_id = models.CharField("ID lệnh chờ", max_length=64, blank=True, default="")
    last_seen_at = models.DateTimeField("Lần thiết bị kết nối cuối", null=True, blank=True)
    last_qr_viewed_at = models.DateTimeField("Lần cuối khách mở trang QR", null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Máy sấy quần áo"
        verbose_name_plural = "Máy sấy quần áo"
        ordering = ("dryer_id",)

    @property
    def is_powered(self):
        return bool(self.power_end_time and self.power_end_time > timezone.now())

    @property
    def remaining_seconds(self):
        if self.power_end_time:
            diff = (self.power_end_time - timezone.now()).total_seconds()
            if diff > 0:
                return max(1, int(diff))
        return 0

    @property
    def remaining_minutes(self):
        rem_sec = self.remaining_seconds
        if rem_sec > 0:
            return max(1, rem_sec // 60)
        return 0

    def add_power_time(self, seconds, include_buffer=False):
        """Cộng thời gian cấp điện cho máy sấy (cộng phút đệm nếu máy đang tắt)."""
        now = timezone.now()
        was_powered = bool(self.power_end_time and self.power_end_time > now)
        base_seconds = max(0, int(seconds))
        if base_seconds <= 0:
            return 0
        buffer_seconds = (
            max(0, int(self.power_buffer_minutes or 0)) * 60
            if (include_buffer and not was_powered)
            else 0
        )
        added_seconds = base_seconds + buffer_seconds
        if was_powered:
            self.power_end_time += timedelta(seconds=added_seconds)
        else:
            self.power_end_time = now + timedelta(seconds=added_seconds)
        self.save(update_fields=("power_end_time", "updated_at"))
        return added_seconds

    def power_off_immediately(self):
        """Ngắt điện máy sấy ngay lập tức."""
        self.power_end_time = timezone.now()
        self.save(update_fields=("power_end_time", "updated_at"))

    def __str__(self):
        status = f"Đang bật điện ({self.remaining_minutes}p)" if self.is_powered else "Đang tắt (Sẵn sàng)"
        return f"{self.dryer_id} - {status}"


class DryerPackage(models.Model):
    name = models.CharField("Tên gói sấy", max_length=60)
    duration_minutes = models.PositiveSmallIntegerField("Thời gian sấy (Phút)")
    price = models.PositiveIntegerField(
        "Giá tiền (VNĐ)",
        help_text="Mỗi gói đang mở bán nên có mức giá riêng để hệ thống tự khớp chính xác khi nhận chuyển khoản.",
    )
    description = models.CharField("Gợi ý chế độ / quần áo", max_length=140, blank=True, default="")
    sort_order = models.PositiveSmallIntegerField("Thứ tự hiển thị", default=0)
    is_active = models.BooleanField("Đang mở bán", default=True)

    class Meta:
        verbose_name = "Gói sấy quần áo"
        verbose_name_plural = "Gói sấy quần áo"
        ordering = ("sort_order", "duration_minutes", "id")

    def __str__(self):
        return f"{self.name} ({self.duration_minutes} phút - {self.price:,}đ)"


class DryerPaymentLog(models.Model):
    dryer = models.ForeignKey(Dryer, on_delete=models.CASCADE, related_name="payments")
    package = models.ForeignKey(
        DryerPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments",
    )
    amount = models.IntegerField("Số tiền (VNĐ)")
    duration_sec = models.IntegerField("Thời gian cấp điện (Giây)")
    content = models.CharField("Nội dung CK", max_length=255)
    external_id = models.CharField(
        "Mã giao dịch ngân hàng",
        max_length=191,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
    )
    created_at = models.DateTimeField("Thời gian", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Lịch sử thanh toán máy sấy"
        verbose_name_plural = "Lịch sử thanh toán máy sấy"
        ordering = ("-created_at",)

    def __str__(self):
        local_created = timezone.localtime(self.created_at)
        return f"{self.dryer.dryer_id} - {self.amount:,}đ ({local_created.strftime('%H:%M %d/%m')})"