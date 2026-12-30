import base64
from functools import lru_cache
import hmac
import json
import re
import urllib.parse
import urllib.request
import uuid
import hashlib
from datetime import timedelta
from django.conf import settings
from django.http import JsonResponse, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.db import IntegrityError, transaction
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
    VIETQR_BANK_BINS,
)

BANK_ID = "TPB"                  # Mã ngân hàng của bạn
BANK_ACQ_ID = 970423             # Mã BIN NAPAS của TPBank
ACCOUNT_NO = "37312101986"       # Số tài khoản của bạn
ACCOUNT_NAME = "DO NGOC TUAN"   # Tên chủ tài khoản

MINUTE_PRICE = 2000

QR_PACKAGES = ((10, 20000), (20, 40000), (30, 60000))
QR_PING_COOLDOWN_SECONDS = 60
QR_PING_TTL_SECONDS = 120
QR_PING_BLINK_COUNT = 3


def _verify_sepay_webhook_auth(request):
    """Xác thực header Authorization: Apikey <SEPAY_API_KEY> từ SePay (fail-closed)."""
    expected_key = (getattr(settings, "SEPAY_API_KEY", "") or "").strip()
    lower_key = expected_key.lower()
    if (
        len(expected_key) < 16
        or len(set(expected_key)) < 5
        or lower_key.startswith("replace-with-")
        or lower_key in ("changeme", "change-me", "your-api-key", "secret")
    ):
        return False, 503, "Payment webhook API key is not configured"
    auth_header = (request.headers.get("Authorization") or "").strip()
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "apikey":
        return False, 401, "Unauthorized"
    provided_key = parts[1].strip()
    if not provided_key or not hmac.compare_digest(provided_key, expected_key):
        return False, 401, "Unauthorized"
    return True, 200, ""


def rental_duration_for_amount(amount):
    if amount <= 0 or amount % MINUTE_PRICE != 0:
        return 0
    return amount // MINUTE_PRICE * 60


def _available_qr_packages(available_minutes):
    if available_minutes >= 30:
        return QR_PACKAGES
    if available_minutes >= 20:
        return ((10, 20000), (20, 40000))
    if available_minutes >= 10:
        return ((10, 20000),)
    return ()


def _bike_code_key(value):
    return re.sub(r"[\s_-]+", "", value).casefold()


def _matching_bikes(bike_id):
    requested_key = _bike_code_key(bike_id)
    return [
        bike
        for bike in Bike.objects.all().order_by("id")
        if _bike_code_key(bike.bike_id) == requested_key
    ]


def _preferred_bike(bikes):
    default_name = Bike._meta.get_field("name").default
    return sorted(
        bikes,
        key=lambda bike: (bike.name == default_name, -bike.id),
    )[0]


def _get_bike(bike_id):
    matches = _matching_bikes(bike_id)
    return _preferred_bike(matches) if matches else None


def _matching_dryers(dryer_id):
    requested_key = _bike_code_key(dryer_id)
    return [
        dryer
        for dryer in Dryer.objects.all().order_by("id")
        if _bike_code_key(dryer.dryer_id) == requested_key
    ]


def _get_dryer(dryer_id):
    matches = _matching_dryers(dryer_id)
    if not matches:
        return None
    default_name = Dryer._meta.get_field("name").default
    return sorted(
        matches,
        key=lambda dryer: (dryer.name == default_name, -dryer.id),
    )[0]


def _point_in_polygon(latitude, longitude, polygon):
    inside = False
    for index, current in enumerate(polygon):
        previous = polygon[index - 1]
        current_lat, current_lon = current
        previous_lat, previous_lon = previous
        crosses = (current_lon > longitude) != (previous_lon > longitude)
        if crosses:
            edge_latitude = (
                (previous_lat - current_lat)
                * (longitude - current_lon)
                / (previous_lon - current_lon)
            ) + current_lat
            if latitude < edge_latitude:
                inside = not inside
    return inside


def _valid_polygon(polygon):
    if not isinstance(polygon, list) or len(polygon) < 3:
        return False
    return all(
        isinstance(point, list)
        and len(point) == 2
        and -90 <= float(point[0]) <= 90
        and -180 <= float(point[1]) <= 180
        for point in polygon
    )


def rent_bike_view(request, bike_id):
    bike = _get_bike(bike_id)
    if bike is None:
        return HttpResponse(
            "<h2 style='text-align:center;margin-top:50px;'>"
            "Xe không tồn tại hoặc đã bị xóa."
            "</h2>",
            status=404,
        )

    if not bike.is_active:
        return HttpResponse("<h2 style='text-align:center;margin-top:50px;'>Xe đang tạm ngưng bảo trì. Vui lòng chọn xe bên cạnh!</h2>")

    # Ghi nhận khách vừa mở trang QR để tạm rút chu kỳ sync ESP32 xuống nhanh (Adaptive Polling),
    # đồng thời xếp lệnh nháy đèn 3 nhịp (QR_PING) có cooldown nếu xe đang rảnh và không có lệnh khác chờ.
    now = timezone.now()
    with transaction.atomic():
        bike = Bike.objects.select_for_update().get(pk=bike.pk)
        bike.last_qr_viewed_at = now
        update_fields = ["last_qr_viewed_at"]
        is_currently_rented = bool(bike.rental_end_time and bike.rental_end_time > now)
        cooldown_passed = (
            bike.last_qr_ping_at is None
            or (now - bike.last_qr_ping_at).total_seconds() >= QR_PING_COOLDOWN_SECONDS
        )
        if (
            request.method == "GET"
            and bike.is_active
            and not is_currently_rented
            and bike.geofence_inside
            and (not bike.pending_command or bike.pending_command == "QR_PING")
            and cooldown_passed
        ):
            bike.pending_command = "QR_PING"
            bike.pending_duration = 0
            bike.pending_command_id = uuid.uuid4().hex
            bike.last_qr_ping_at = now
            update_fields.extend((
                "pending_command",
                "pending_duration",
                "pending_command_id",
                "last_qr_ping_at",
            ))
        bike.save(update_fields=tuple(update_fields))

    clean_bike_id = bike.bike_id.replace("_", "")
    try:
        requested_amount = max(0, int(request.GET.get("amount", 20000)))
    except (TypeError, ValueError):
        requested_amount = 20000
    available_minutes = bike.remaining_daily_minutes()
    qr_packages = _available_qr_packages(available_minutes)
    package_amounts = {package_amount for _, package_amount in qr_packages}
    amount = requested_amount if requested_amount in package_amounts else (
        qr_packages[0][1] if qr_packages else 0
    )
    selected_minutes = next(
        (minutes for minutes, package_amount in qr_packages if package_amount == amount),
        0,
    )
    transfer_content = f"THUEXE {clean_bike_id}"
    bank_config = BankAccountConfig.get_active()
    qr_ver = bank_config.qr_version()
    qr_url = f"/api/qr/{bike.bike_id}/?amount={amount}&v={qr_ver}"
    qr_download_url = f"/api/qr/{bike.bike_id}/?amount={amount}&v={qr_ver}&download=1"

    # Lấy số giây hiện tại lúc khách vừa mở trang web (để so sánh khi có tiền mới vào)
    initial_rem_sec = 0
    if bike.is_rented:
        initial_rem_sec = max(0, int((bike.rental_end_time - timezone.now()).total_seconds()))

    if bike.is_rented:
        status_banner = f"""
        <div id="status-banner" class="status-banner" style="background:#fff3cd; color:#856404; font-weight:bold;">
            ⚡ Xe đang hoạt động (Còn <span id="banner-mins">{bike.remaining_minutes}</span> phút).<br>
            Quét mã bên dưới nếu bạn muốn MUA THÊM GIỜ!
        </div>
        """
    else:
        status_banner = """
        <div id="status-banner" class="status-banner" style="background:#d4edda; color:#155724; font-weight:bold;">
            ✅ Xe đang sẵn sàng phục vụ!
        </div>
        """

    html = f"""
    <!DOCTYPE html>
    <html lang="vi">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Thuê Xe Điện - {bike.bike_id}</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                margin: 0;
                min-height: 100vh;
                padding: 5px 0 20px;
                background: #f4f7f6;
                color: #111;
                font-family: Arial, sans-serif;
                text-align: center;
            }}
            .card {{
                width: min(100%, 550px);
                min-height: 100vh;
                margin: 0 auto;
                padding: 34px 22px 24px;
                background: #fff;
                border-radius: 12px;
                box-shadow: 0 4px 10px rgba(0,0,0,0.08);
            }}
            h2 {{
                margin: 14px auto 28px;
                max-width: 500px;
                font-size: clamp(25px, 5vw, 31px);
                line-height: 1.15;
            }}
            .status-banner {{
                margin: 0 0 18px;
                padding: 13px 10px;
                border-radius: 10px;
                font-size: 20px;
            }}
            .package-label {{
                margin: 0 0 18px;
                font-size: 20px;
            }}
            .package-options {{
                display: flex;
                justify-content: center;
                flex-wrap: wrap;
                gap: 8px;
            }}
            .btn {{
                display: inline-block;
                min-width: 126px;
                padding: 12px 13px;
                background: #e9ecef;
                color: #333;
                border: 1px solid #ced4da;
                text-decoration: none;
                border-radius: 7px;
                font-size: 16px;
                font-weight: bold;
            }}
            .btn:hover {{ background: #dde2e6; }}
            .btn.btn-active {{
                background: #087df5;
                color: white;
                border-color: #087df5;
            }}
            .btn.btn-active:hover {{ background: #0568d0; }}
            .qr-image {{
                display: block;
                width: min(100%, 280px);
                margin: 27px auto 0;
                border: 1px solid #264a85;
                border-radius: 0;
                user-select: none;
                -webkit-user-select: none;
                cursor: pointer;
            }}
            .qr-hint {{
                margin: 10px 0 0;
                color: #087df5;
                font-size: 14px;
                font-weight: bold;
            }}
            .waiting-message {{
                margin: 28px 0 0;
                color: #ef4b4b;
                font-size: 21px;
                font-weight: bold;
                line-height: 1.4;
            }}
            .waiting-message small {{
                display: block;
                color: #555;
                font-size: 16px;
                font-weight: normal;
                line-height: 1.35;
            }}
            @media (max-width: 420px) {{
                .card {{ padding: 25px 14px 20px; }}
                .btn {{ min-width: 0; flex: 1 1 100px; font-size: 14px; }}
                .status-banner, .package-label {{ font-size: 17px; }}
                .waiting-message {{ font-size: 19px; }}
            }}

            /* Giao diện thông báo mở khóa thành công (Mặc định ẩn, hiện lên khi nhận được tiền) */
            #success-box {{
                display: none;
                background: #e8f5e9;
                border: 2px solid #28a745;
                color: #155724;
                padding: 25px 15px;
                border-radius: 12px;
                margin-top: 15px;
                animation: popIn 0.4s ease;
            }}
            @keyframes popIn {{
                0% {{ transform: scale(0.8); opacity: 0; }}
                100% {{ transform: scale(1); opacity: 1; }}
            }}
            .timer-big {{ font-size: 32px; font-weight: bold; color: #28a745; margin: 10px 0; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h2>{bike.name}<br>({bike.bike_id})</h2>
            {status_banner}

            <!-- HỘP THÔNG BÁO THÀNH CÔNG (Tự động bật lên khi chuyển khoản xong) -->
            <div id="success-box">
                <div style="font-size: 50px;">🎉</div>
                <h3 style="color: #28a745; margin: 10px 0;">ĐÃ MỞ KHÓA XE THÀNH CÔNG!</h3>
                <p id="esp-sync-msg" style="font-size: 14px; color: #555;">
                    Hệ thống đã nhận được thanh toán và bật điện xe. Chúc bạn dạo hồ vui vẻ!
                </p>
                <div class="timer-big" id="countdown-display">--:--</div>
                <p style="font-size: 13px; color: #666;">Thời gian sử dụng còn lại</p>
                <button onclick="document.getElementById('qr-section').style.display='block'; this.style.display='none';"
                        style="margin-top:10px; padding:8px 15px; background:#17a2b8; color:white; border:none; border-radius:6px; cursor:pointer; font-weight:bold;">
                    + Mua thêm giờ
                </button>
            </div>

            <!-- KHU VỰC CHỌN GÓI & QUÉT MÃ QR -->
            <div id="qr-section">
                <p class="package-label">Bấm chọn gói thời gian:</p>
                <div class="package-options">
                    {"".join(
                        f'<a class="btn{" btn-active" if package_amount == amount else ""}" href="?amount={package_amount}">{minutes} Phút ({package_amount:,}đ)</a>'
                        for minutes, package_amount in qr_packages
                    )}
                </div>
                {(
                    f'<img id="qr-image" class="qr-image" src="{qr_url}" alt="Mã VietQR" />'
                    f'<p id="qr-save-status" class="qr-hint">👆 Bấm giữ vào mã QR để tải ảnh về điện thoại</p>'
                    f'<p class="waiting-message">⏳ Đang chờ thanh toán...'
                    f'<small>QR này có giá {amount:,}đ, tương ứng {selected_minutes} phút.</small></p>'
                    if selected_minutes > 0
                    else '<p class="waiting-message">⚠️ Xin lỗi, tạm ngừng phục vụ.<small>Thời gian PIN còn lại dưới 10 phút.</small></p>'
                )}
            </div>
        </div>

        <script>
            let initialSec = {initial_rem_sec};
            let currentRemSec = initialSec;
            let isUnlockedTriggered = false;

            function formatTime(sec) {{
                let m = Math.floor(sec / 60);
                let s = sec % 60;
                return (m < 10 ? "0" + m : m) + ":" + (s < 10 ? "0" + s : s);
            }}

            // Hàm chuyển giao diện sang trạng thái "BÁO HẾT GIỜ"
            function showExpiredMessage() {{
                isUnlockedTriggered = false;
                initialSec = 0;
                document.getElementById("success-box").style.display = "none";
                document.getElementById("qr-section").style.display = "block";

                let banner = document.getElementById("status-banner");
                banner.style.display = "block";
                banner.style.background = "#f8d7da";
                banner.style.color = "#721c24";
                banner.innerHTML = "⏰ <b>ĐÃ HẾT GIỜ THUÊ & KHÓA XE!</b><br>Cảm ơn bạn đã sử dụng dịch vụ. Quét mã bên dưới nếu bạn muốn thuê tiếp!";

                if (navigator.vibrate) navigator.vibrate([300, 100, 300, 100, 300]);
            }}

            // Bấm giữ mã QR để tải ảnh PNG thật về điện thoại
            (function setupQrLongPress() {{
                const qrImg = document.getElementById("qr-image");
                const qrStatus = document.getElementById("qr-save-status");
                if (!qrImg) return;

                const downloadUrl = "{qr_download_url}";
                const fileName = "VietQR_{clean_bike_id}_{amount}.png";
                let pressTimer = null;
                let startX = 0;
                let startY = 0;

                function downloadQr() {{
                    const a = document.createElement("a");
                    a.href = downloadUrl;
                    a.download = fileName;
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                    if (navigator.vibrate) navigator.vibrate(50);
                    if (qrStatus) {{
                        qrStatus.innerText = "✅ Đang tải ảnh mã QR về điện thoại...";
                        setTimeout(() => {{
                            qrStatus.innerText = "👆 Bấm giữ vào mã QR để tải ảnh về điện thoại";
                        }}, 2500);
                    }}
                }}

                function cancelPress() {{
                    if (pressTimer) {{
                        clearTimeout(pressTimer);
                        pressTimer = null;
                    }}
                }}

                function startPress(x, y) {{
                    cancelPress();
                    startX = x;
                    startY = y;
                    pressTimer = setTimeout(() => {{
                        pressTimer = null;
                        downloadQr();
                    }}, 550);
                }}

                qrImg.addEventListener("touchstart", (e) => {{
                    if (e.touches.length === 1) {{
                        startPress(e.touches[0].clientX, e.touches[0].clientY);
                    }}
                }}, {{ passive: true }});
                qrImg.addEventListener("touchmove", (e) => {{
                    if (!pressTimer || e.touches.length !== 1) return;
                    const dx = Math.abs(e.touches[0].clientX - startX);
                    const dy = Math.abs(e.touches[0].clientY - startY);
                    if (dx > 12 || dy > 12) cancelPress();
                }}, {{ passive: true }});
                qrImg.addEventListener("touchend", cancelPress);
                qrImg.addEventListener("touchcancel", cancelPress);

                qrImg.addEventListener("mousedown", (e) => startPress(e.clientX, e.clientY));
                qrImg.addEventListener("mouseup", cancelPress);
                qrImg.addEventListener("mouseleave", cancelPress);
            }})();

            // Đếm ngược từng giây trên màn hình
            setInterval(() => {{
                if (currentRemSec > 0) {{
                    currentRemSec--;
                    document.getElementById("countdown-display").innerText = formatTime(currentRemSec);

                    // Cảnh báo đổi màu đồng hồ sang Đỏ khi còn dưới 60 giây
                    if (currentRemSec <= 60) {{
                        document.getElementById("countdown-display").style.color = "#dc3545";
                    }} else {{
                        document.getElementById("countdown-display").style.color = "#28a745";
                    }}

                    // Khi đếm ngược chạm 0 -> Báo hết giờ ngay!
                    if (currentRemSec === 0 && isUnlockedTriggered) {{
                        showExpiredMessage();
                    }}
                }}
            }}, 1000);

            // Đồng bộ với Server mỗi 2 giây
            setInterval(() => {{
                fetch('/api/status/{bike.bike_id}/')
                    .then(res => res.json())
                    .then(data => {{
                        // 1. Khi khách vừa nạp tiền (hoặc mua thêm giờ)
                        if (data.is_rented && data.remaining_seconds > initialSec + 10) {{
                            currentRemSec = data.remaining_seconds;
                            initialSec = data.remaining_seconds;

                            document.getElementById("qr-section").style.display = "none";
                            document.getElementById("status-banner").style.display = "none";
                            document.getElementById("success-box").style.display = "block";
                            document.getElementById("countdown-display").innerText = formatTime(currentRemSec);

                            if (!isUnlockedTriggered && navigator.vibrate) {{
                                navigator.vibrate([200, 100, 200]);
                            }}
                            isUnlockedTriggered = true;
                        }}

                        // 2. Nếu đang chạy mà hết giờ trên Server (hoặc Chủ xe bấm Khóa khẩn cấp từ Admin)
                        if (isUnlockedTriggered && !data.is_rented) {{
                            currentRemSec = 0;
                            showExpiredMessage();
                        }}

                        // 3. Cập nhật xác nhận từ mạch ESP32
                        if (isUnlockedTriggered) {{
                            if (data.esp32_confirmed) {{
                                document.getElementById("esp-sync-msg").innerHTML = "✅ <b>Xe đã bật điện!</b> Bạn có thể vặn ga di chuyển ngay.";
                            }} else {{
                                document.getElementById("esp-sync-msg").innerHTML = "⏳ Đang gửi tín hiệu bật điện xuống xe (chờ 2-3 giây)...";
                            }}
                        }}
                    }})
                    .catch(err => console.log(err));
            }}, 2000);
        </script>
    </body>
    </html>
    """
    return HttpResponse(html)


@csrf_exempt
def gps_update_api(request, bike_id):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    bike = _get_bike(bike_id)
    if bike is None:
        return JsonResponse({"error": "Bike not found"}, status=404)

    try:
        data = json.loads(request.body.decode("utf-8"))
        latitude = float(data["latitude"])
        longitude = float(data["longitude"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse(
            {"error": "JSON must contain numeric latitude and longitude"},
            status=400,
        )

    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return JsonResponse({"error": "Invalid GPS coordinates"}, status=400)

    geofence = Geofence.objects.filter(is_active=True).first()
    if geofence is None or not _valid_polygon(geofence.polygon):
        return JsonResponse({"error": "Active geofence is not configured"}, status=503)

    is_inside = _point_in_polygon(latitude, longitude, geofence.polygon)
    previous_state = bike.geofence_inside
    now = timezone.now()
    GeofenceEvent.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
    bike.latitude = latitude
    bike.longitude = longitude
    bike.geofence_inside = is_inside
    bike.last_gps_at = now
    bike.save(update_fields=("latitude", "longitude", "geofence_inside", "last_gps_at", "updated_at"))

    if previous_state != is_inside or not is_inside:
        GeofenceEvent.objects.create(
            bike=bike,
            latitude=latitude,
            longitude=longitude,
            is_inside=is_inside,
        )

    return JsonResponse({
        "success": True,
        "bike": bike.bike_id,
        "inside_geofence": is_inside,
        "action": "alert_only" if not is_inside else "none",
    })


@csrf_exempt
def payment_webhook(request):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    auth_ok, auth_status, auth_error = _verify_sepay_webhook_auth(request)
    if not auth_ok:
        return JsonResponse({"success": False, "error": auth_error}, status=auth_status)

    try:
        data = json.loads(request.body.decode("utf-8"))
        if not isinstance(data, dict):
            return JsonResponse(
                {"success": False, "error": "Invalid JSON payload"},
                status=400,
            )

        transfer_type = str(data.get("transferType") or "").strip().lower()
        if transfer_type != "in":
            return JsonResponse({"success": True, "message": "Ignored: non-incoming transfer"})

        active_account_no = (BankAccountConfig.get_active().account_no or "").strip()
        account_number = str(
            data.get("accountNumber") or data.get("account") or ""
        ).strip()
        if not active_account_no or not account_number or account_number != active_account_no:
            return JsonResponse(
                {"success": True, "message": "Ignored: missing or mismatched account"}
            )

        content = str(data.get("content") or data.get("description") or "").upper()
        amount = int(data.get("transferAmount") or data.get("amount") or 0)
        external_id = next(
            (
                str(data[key]).strip()
                for key in (
                    "id", "transferId", "transactionId", "transaction_id",
                    "referenceCode", "reference_code",
                )
                if data.get(key) is not None and str(data[key]).strip()
            ),
            None,
        )
        if external_id is None:
            fallback = json.dumps(
                {
                    "content": content,
                    "amount": amount,
                    "date": data.get("transactionDate")
                    or data.get("transferDate")
                    or data.get("date"),
                    "account": data.get("accountNumber") or data.get("account"),
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            external_id = "fallback-" + hashlib.sha256(fallback.encode("utf-8")).hexdigest()

        match = re.search(
            r"THUEXE\s*((?:BIKE|XE)[\s_-]*\d+)",
            content,
        )
        if match:
            bike = _get_bike(match.group(1))
            if bike is None:
                return JsonResponse(
                    {"success": True, "message": "Ignored: bike not found"}
                )

            duration_sec = rental_duration_for_amount(amount)

            if duration_sec > 0:
                try:
                    with transaction.atomic():
                        bike = Bike.objects.select_for_update().get(pk=bike.pk)
                        existing = PaymentLog.objects.filter(
                            external_id=external_id
                        ).select_related("bike").first()
                        if existing:
                            now = timezone.now()
                            remaining = 0
                            if (
                                existing.bike.rental_end_time
                                and existing.bike.rental_end_time > now
                            ):
                                remaining = max(
                                    1,
                                    int((existing.bike.rental_end_time - now).total_seconds()),
                                )
                            return JsonResponse({
                                "success": True,
                                "bike": existing.bike.bike_id,
                                "added_sec": 0,
                                "duplicate": True,
                                "remaining_seconds": remaining,
                            })
                        was_rented = bike.is_rented
                        added_sec = bike.add_rental_time(duration_sec)
                        if added_sec <= 0:
                            PaymentLog.objects.create(
                                bike=bike,
                                amount=amount,
                                duration_sec=0,
                                content=content,
                                external_id=external_id,
                            )
                            return JsonResponse({
                                "success": False,
                                "message": "Xe đã hết hạn mức PIN 90 phút hôm nay",
                            }, status=409)
                        command_id = uuid.uuid4().hex
                        if bike.pending_command == "UNLOCK":
                            bike.pending_duration += added_sec
                        else:
                            bike.pending_duration = added_sec
                        bike.pending_command = "UNLOCK"
                        auto_light = PowerSavingConfig.get_active().should_auto_enable_light()
                        bike.light_enabled = (
                            bool(bike.light_enabled or auto_light) if was_rented else auto_light
                        )
                        bike.pending_command_id = command_id
                        bike.last_qr_viewed_at = None
                        bike.save(update_fields=(
                            "pending_command",
                            "pending_duration",
                            "pending_command_id",
                            "light_enabled",
                            "last_qr_viewed_at",
                        ))
                        PaymentLog.objects.create(
                            bike=bike,
                            amount=amount,
                            duration_sec=added_sec,
                            content=content,
                            external_id=external_id,
                        )
                except IntegrityError:
                    existing = PaymentLog.objects.filter(
                        external_id=external_id
                    ).select_related("bike").first()
                    if existing:
                        now = timezone.now()
                        remaining = 0
                        if (
                            existing.bike.rental_end_time
                            and existing.bike.rental_end_time > now
                        ):
                            remaining = max(
                                1,
                                int((existing.bike.rental_end_time - now).total_seconds()),
                            )
                        return JsonResponse({
                            "success": True,
                            "bike": existing.bike.bike_id,
                            "added_sec": 0,
                            "duplicate": True,
                            "remaining_seconds": remaining,
                        })
                    raise
                return JsonResponse({
                    "success": True,
                    "bike": bike.bike_id,
                    "added_sec": added_sec,
                    "command_id": command_id,
                })

        dryer_match = re.search(
            r"SAY(?:DO)?\s*((?:DRYER|MAY|MS)[\s_-]*\d+)",
            content,
        )
        if dryer_match:
            dryer = _get_dryer(dryer_match.group(1))
            if dryer is None or not dryer.is_active:
                return JsonResponse(
                    {"success": True, "message": "Ignored: dryer not found or inactive"}
                )

            package = (
                DryerPackage.objects.filter(is_active=True, price=amount)
                .order_by("sort_order", "duration_minutes", "id")
                .first()
            )
            if package is None:
                return JsonResponse(
                    {"success": True, "message": "Ignored: no matching dryer package"}
                )

            try:
                with transaction.atomic():
                    dryer = Dryer.objects.select_for_update().get(pk=dryer.pk)
                    existing = (
                        DryerPaymentLog.objects.filter(external_id=external_id)
                        .select_related("dryer")
                        .first()
                    )
                    if existing:
                        return JsonResponse({
                            "success": True,
                            "dryer": existing.dryer.dryer_id,
                            "added_sec": 0,
                            "duplicate": True,
                            "remaining_seconds": existing.dryer.remaining_seconds,
                        })

                    added_sec = dryer.add_power_time(
                        package.duration_minutes * 60,
                        include_buffer=True,
                    )
                    command_id = uuid.uuid4().hex
                    if dryer.pending_command == "POWER_ON":
                        dryer.pending_duration += added_sec
                    else:
                        dryer.pending_duration = added_sec
                    dryer.pending_command = "POWER_ON"
                    dryer.pending_command_id = command_id
                    dryer.last_qr_viewed_at = None
                    dryer.save(update_fields=(
                        "pending_command",
                        "pending_duration",
                        "pending_command_id",
                        "last_qr_viewed_at",
                    ))
                    DryerPaymentLog.objects.create(
                        dryer=dryer,
                        package=package,
                        amount=amount,
                        duration_sec=added_sec,
                        content=content,
                        external_id=external_id,
                    )
            except IntegrityError:
                existing = (
                    DryerPaymentLog.objects.filter(external_id=external_id)
                    .select_related("dryer")
                    .first()
                )
                if existing:
                    return JsonResponse({
                        "success": True,
                        "dryer": existing.dryer.dryer_id,
                        "added_sec": 0,
                        "duplicate": True,
                        "remaining_seconds": existing.dryer.remaining_seconds,
                    })
                raise

            return JsonResponse({
                "success": True,
                "dryer": dryer.dryer_id,
                "package": package.name,
                "added_sec": added_sec,
                "command_id": command_id,
            })

        return JsonResponse({"success": True, "message": "Ignored"})
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)
    except Exception:
        return JsonResponse({"success": False, "error": "Webhook processing failed"}, status=500)


@csrf_exempt
def esp32_sync_api(request, bike_id):
    bike = _get_bike(bike_id)
    if bike is None:
        return JsonResponse({"error": "Bike not found"}, status=404)

    # Cập nhật điện áp ắc quy và tọa độ GPS gộp chung trong /api/sync/ (nếu có)
    batt = request.GET.get("batt")
    batt_value = None
    if batt:
        try:
            batt_value = float(batt)
        except ValueError:
            pass

    gps_coords = None
    raw_lat = request.GET.get("lat")
    raw_lon = request.GET.get("lon")
    if raw_lat is not None and raw_lon is not None:
        try:
            lat_val = float(raw_lat)
            lon_val = float(raw_lon)
            if (
                -90 <= lat_val <= 90
                and -180 <= lon_val <= 180
                and (lat_val != 0.0 or lon_val != 0.0)
            ):
                gps_coords = (lat_val, lon_val)
        except ValueError:
            pass

    ack_id = request.GET.get("ack", "").strip()
    gps_updated = False
    with transaction.atomic():
        bike = Bike.objects.select_for_update().get(pk=bike.pk)
        now = timezone.now()
        bike.last_seen_at = now
        update_fields = ["last_seen_at"]
        if ack_id and bike.pending_command_id == ack_id:
            bike.pending_command = ""
            bike.pending_duration = 0
            bike.pending_command_id = ""
            update_fields.extend((
                "pending_command",
                "pending_duration",
                "pending_command_id",
            ))

        if batt_value is not None:
            bike.battery_volts = batt_value
            update_fields.append("battery_volts")

        if gps_coords is not None:
            lat_val, lon_val = gps_coords
            bike.latitude = lat_val
            bike.longitude = lon_val
            bike.last_gps_at = now
            update_fields.extend(("latitude", "longitude", "last_gps_at", "updated_at"))
            geofence = Geofence.objects.filter(is_active=True).first()
            if geofence is not None and _valid_polygon(geofence.polygon):
                is_inside = _point_in_polygon(lat_val, lon_val, geofence.polygon)
                previous_state = bike.geofence_inside
                GeofenceEvent.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
                bike.geofence_inside = is_inside
                update_fields.append("geofence_inside")
                if previous_state != is_inside or not is_inside:
                    GeofenceEvent.objects.create(
                        bike=bike,
                        latitude=lat_val,
                        longitude=lon_val,
                        is_inside=is_inside,
                    )
                gps_updated = True

        # Tự hủy lệnh QR_PING đã quá hạn (VD khách quét lúc xe ngủ đêm), xe đã thuê hoặc vừa ra ngoài vùng.
        is_currently_rented = bool(bike.rental_end_time and bike.rental_end_time > now)
        if bike.pending_command == "QR_PING":
            ping_expired = (
                bike.last_qr_ping_at is None
                or (now - bike.last_qr_ping_at).total_seconds() > QR_PING_TTL_SECONDS
            )
            if is_currently_rented or not bike.geofence_inside or ping_expired:
                bike.pending_command = ""
                bike.pending_duration = 0
                bike.pending_command_id = ""
                update_fields.extend((
                    "pending_command",
                    "pending_duration",
                    "pending_command_id",
                ))

        # Tự chữa lành nếu có pending_command nhưng thiếu command_id (tránh kẹt lệnh vĩnh viễn)
        if bike.pending_command and not bike.pending_command_id:
            bike.pending_command_id = uuid.uuid4().hex
            if "pending_command_id" not in update_fields:
                update_fields.append("pending_command_id")

        if update_fields:
            bike.save(update_fields=tuple(dict.fromkeys(update_fields)))

        cmd = bike.pending_command
        dur = bike.pending_duration
        command_id = bike.pending_command_id
        remaining_seconds = 0
        if bike.rental_end_time and bike.rental_end_time > now:
            remaining_seconds = max(
                1,
                int((bike.rental_end_time - now).total_seconds()),
            )
        is_rented = remaining_seconds > 0
        light_enabled = bike.light_enabled
        geofence_inside = bike.geofence_inside
        last_qr_viewed_at = bike.last_qr_viewed_at

    power_cfg = PowerSavingConfig.get_active()
    qr_boost_active = (not is_rented) and power_cfg.is_qr_boost_active(
        last_qr_viewed_at, now=now
    )
    sync_interval = power_cfg.compute_sync_interval(
        is_rented=is_rented,
        last_qr_viewed_at=last_qr_viewed_at,
        now=now,
    )
    gps_enabled = bool(is_rented or power_cfg.force_gps_when_locked)
    if is_rented or bool(cmd):
        sleep_seconds, sleep_until_epoch = 0, 0
    else:
        sleep_seconds, sleep_until_epoch = power_cfg.compute_night_sleep_window(now)

    return JsonResponse({
        "command": cmd if cmd else "NONE",
        "duration": dur,
        "command_id": command_id,
        "blink_count": QR_PING_BLINK_COUNT if cmd == "QR_PING" else 0,
        "remaining_seconds": remaining_seconds,
        "is_rented": is_rented,
        "light_enabled": light_enabled,
        "geofence_inside": geofence_inside,
        "gps_updated": gps_updated,
        "sync_interval": sync_interval,
        "qr_boost_active": qr_boost_active,
        "gps_enabled": gps_enabled,
        "parked_gps_interval": int(power_cfg.parked_gps_interval_minutes or 0),
        "sleep_seconds": sleep_seconds,
        "sleep_until_epoch": sleep_until_epoch,
        "server_epoch": int(now.timestamp()),
    })

def bike_status_api(request, bike_id):
    bike = _get_bike(bike_id)
    if bike is None:
        return JsonResponse({"error": "Bike not found"}, status=404)

    now = timezone.now()
    remaining_seconds = 0
    if bike.rental_end_time and bike.rental_end_time > now:
        remaining_seconds = max(1, int((bike.rental_end_time - now).total_seconds()))
    is_rented = remaining_seconds > 0

    return JsonResponse({
        "is_rented": is_rented,
        "remaining_minutes": max(1, remaining_seconds // 60) if is_rented else 0,
        "remaining_seconds": remaining_seconds,
        "esp32_confirmed": not bool(bike.pending_command) and not bool(bike.pending_command_id),
    })


def _decode_vietqr_data_url(qr_data_url):
    match = re.match(
        r"^data:image/(png|jpeg);base64,([A-Za-z0-9+/=\s]+)$",
        str(qr_data_url or "").strip(),
    )
    if not match:
        raise ValueError("Invalid VietQR qrDataURL")
    img_type = match.group(1)
    return base64.b64decode(match.group(2)), f"image/{img_type}"


@lru_cache(maxsize=128)
def _fetch_vietqr_png_with_info(bank_code, acq_id, account_no, account_name, transfer_content, amount):
    payload = json.dumps({
        "accountNo": account_no,
        "accountName": account_name,
        "acqId": acq_id,
        "amount": amount,
        "addInfo": transfer_content,
        "format": "text",
        "template": "compact2",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.vietqr.io/v2/generate",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if result.get("code") != "00":
        raise RuntimeError(f"VietQR error: {result.get('desc')}")
    return _decode_vietqr_data_url(result["data"]["qrDataURL"])


def _fetch_vietqr_png(bank_code, acq_id, account_no, account_name, clean_bike_id, amount):
    return _fetch_vietqr_png_with_info(
        bank_code,
        acq_id,
        account_no,
        account_name,
        f"THUEXE {clean_bike_id}",
        amount,
    )


def bike_qr_image_api(request, bike_id):
    bike = _get_bike(bike_id)
    if bike is None:
        return HttpResponse("Bike not found", status=404)

    clean_bike_id = bike.bike_id.replace("_", "")
    try:
        amount = max(0, int(request.GET.get("amount", 20000)))
    except (TypeError, ValueError):
        amount = 20000
    if amount <= 0:
        amount = 20000

    bank_config = BankAccountConfig.get_active()
    try:
        image_bytes, content_type = _fetch_vietqr_png(
            bank_config.bank_code,
            bank_config.acq_id,
            bank_config.account_no,
            bank_config.account_name,
            clean_bike_id,
            amount,
        )
    except Exception:
        transfer_content = f"THUEXE {clean_bike_id}"
        encoded_content = urllib.parse.quote(transfer_content)
        encoded_name = urllib.parse.quote(bank_config.account_name)
        return HttpResponseRedirect(
            f"https://img.vietqr.io/image/{bank_config.bank_code}-{bank_config.account_no}-compact2.png"
            f"?amount={amount}&addInfo={encoded_content}&accountName={encoded_name}"
        )

    ext = "jpg" if content_type == "image/jpeg" else "png"
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    response = HttpResponse(image_bytes, content_type=content_type)
    response["Content-Disposition"] = (
        f'{disposition}; filename="VietQR_{clean_bike_id}_{amount}.{ext}"'
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


def rent_dryer_view(request, dryer_id):
    dryer = _get_dryer(dryer_id)
    if dryer is None:
        return HttpResponse(
            "<h2 style='text-align:center;margin-top:50px;'>"
            "Máy sấy không tồn tại hoặc đã bị xóa."
            "</h2>",
            status=404,
        )

    if not dryer.is_active:
        return HttpResponse(
            "<h2 style='text-align:center;margin-top:50px;'>"
            "Máy sấy đang tạm ngưng bảo trì. Vui lòng chọn máy khác!"
            "</h2>"
        )

    if request.method == "GET":
        now = timezone.now()
        Dryer.objects.filter(pk=dryer.pk).update(last_qr_viewed_at=now)
        dryer.last_qr_viewed_at = now

    packages = list(
        DryerPackage.objects.filter(is_active=True).order_by("sort_order", "duration_minutes", "id")
    )
    for pkg in packages:
        pkg.price_formatted = f"{pkg.price:,}đ".replace(",", ".")

    selected_package = None
    raw_pkg_id = request.GET.get("pkg")
    raw_amount = request.GET.get("amount")
    if raw_pkg_id and str(raw_pkg_id).isdigit():
        pkg_id = int(raw_pkg_id)
        selected_package = next((p for p in packages if p.pk == pkg_id), None)
    if selected_package is None and raw_amount and str(raw_amount).isdigit():
        req_amount = int(raw_amount)
        selected_package = next((p for p in packages if p.price == req_amount), None)
    if selected_package is None and packages:
        selected_package = packages[0]

    clean_dryer_id = dryer.dryer_id.replace("_", "").upper()
    transfer_content = f"SAYDO {clean_dryer_id}"
    bank_config = BankAccountConfig.get_active()
    bank_name = VIETQR_BANK_BINS.get(bank_config.bank_code, (bank_config.bank_code, 0))[0]
    qr_ver = bank_config.qr_version()
    selected_amount = selected_package.price if selected_package else 0
    qr_url = f"/api/dryer/qr/{dryer.dryer_id}/?amount={selected_amount}&v={qr_ver}"
    qr_download_url = f"/api/dryer/qr/{dryer.dryer_id}/?amount={selected_amount}&v={qr_ver}&download=1"

    initial_rem_sec = dryer.remaining_seconds
    total_power_minutes = 0
    if selected_package:
        extra_buffer = 0 if dryer.is_powered else int(dryer.power_buffer_minutes or 0)
        total_power_minutes = selected_package.duration_minutes + extra_buffer

    context = {
        "dryer": dryer,
        "packages": packages,
        "selected_package": selected_package,
        "clean_dryer_id": clean_dryer_id,
        "transfer_content": transfer_content,
        "bank_config": bank_config,
        "bank_name": bank_name,
        "qr_url": qr_url,
        "qr_download_url": qr_download_url,
        "status_url": f"/api/dryer/status/{dryer.dryer_id}/",
        "initial_rem_sec": initial_rem_sec,
        "total_power_minutes": total_power_minutes,
    }
    return render(request, "lottery/dryer_rent.html", context)


def dryer_status_api(request, dryer_id):
    dryer = _get_dryer(dryer_id)
    if dryer is None:
        return JsonResponse({"error": "Dryer not found"}, status=404)

    remaining_seconds = dryer.remaining_seconds
    is_powered = remaining_seconds > 0
    return JsonResponse({
        "is_powered": is_powered,
        "is_active": dryer.is_active,
        "remaining_minutes": max(1, remaining_seconds // 60) if is_powered else 0,
        "remaining_seconds": remaining_seconds,
        "esp32_confirmed": not bool(dryer.pending_command) and not bool(dryer.pending_command_id),
    })


@csrf_exempt
def dryer_sync_api(request, dryer_id):
    dryer = _get_dryer(dryer_id)
    if dryer is None:
        return JsonResponse({"error": "Dryer not found"}, status=404)

    ack_id = request.GET.get("ack", "").strip()
    with transaction.atomic():
        dryer = Dryer.objects.select_for_update().get(pk=dryer.pk)
        now = timezone.now()
        dryer.last_seen_at = now
        update_fields = ["last_seen_at"]

        if ack_id and dryer.pending_command_id == ack_id:
            dryer.pending_command = ""
            dryer.pending_duration = 0
            dryer.pending_command_id = ""
            update_fields.extend((
                "pending_command",
                "pending_duration",
                "pending_command_id",
            ))

        if dryer.pending_command and not dryer.pending_command_id:
            dryer.pending_command_id = uuid.uuid4().hex
            if "pending_command_id" not in update_fields:
                update_fields.append("pending_command_id")

        dryer.save(update_fields=tuple(dict.fromkeys(update_fields)))

        cmd = dryer.pending_command
        dur = dryer.pending_duration
        command_id = dryer.pending_command_id
        remaining_seconds = 0
        if dryer.power_end_time and dryer.power_end_time > now:
            remaining_seconds = max(1, int((dryer.power_end_time - now).total_seconds()))
        is_powered = remaining_seconds > 0
        last_qr_viewed_at = dryer.last_qr_viewed_at

    qr_boost_active = bool(
        (not is_powered)
        and last_qr_viewed_at is not None
        and 0 <= (now - last_qr_viewed_at).total_seconds() <= 240
    )
    if is_powered:
        sync_interval = 10
    elif qr_boost_active:
        sync_interval = 5
    else:
        sync_interval = 20

    return JsonResponse({
        "command": cmd if cmd else "NONE",
        "duration": dur,
        "command_id": command_id,
        "is_powered": is_powered,
        "remaining_seconds": remaining_seconds,
        "sync_interval": sync_interval,
        "qr_boost_active": qr_boost_active,
        "server_epoch": int(now.timestamp()),
    })


def dryer_qr_image_api(request, dryer_id):
    dryer = _get_dryer(dryer_id)
    if dryer is None:
        return HttpResponse("Dryer not found", status=404)

    active_packages = list(
        DryerPackage.objects.filter(is_active=True).order_by("sort_order", "duration_minutes", "id")
    )
    if not active_packages:
        return HttpResponse("No active dryer package", status=400)

    valid_prices = {pkg.price for pkg in active_packages}
    try:
        requested_amount = int(request.GET.get("amount", active_packages[0].price))
    except (TypeError, ValueError):
        requested_amount = active_packages[0].price
    amount = requested_amount if requested_amount in valid_prices else active_packages[0].price

    clean_dryer_id = dryer.dryer_id.replace("_", "").upper()
    transfer_content = f"SAYDO {clean_dryer_id}"
    bank_config = BankAccountConfig.get_active()
    try:
        image_bytes, content_type = _fetch_vietqr_png_with_info(
            bank_config.bank_code,
            bank_config.acq_id,
            bank_config.account_no,
            bank_config.account_name,
            transfer_content,
            amount,
        )
    except Exception:
        encoded_content = urllib.parse.quote(transfer_content)
        encoded_name = urllib.parse.quote(bank_config.account_name)
        return HttpResponseRedirect(
            f"https://img.vietqr.io/image/{bank_config.bank_code}-{bank_config.account_no}-compact2.png"
            f"?amount={amount}&addInfo={encoded_content}&accountName={encoded_name}"
        )

    ext = "jpg" if content_type == "image/jpeg" else "png"
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    response = HttpResponse(image_bytes, content_type=content_type)
    response["Content-Disposition"] = (
        f'{disposition}; filename="VietQR_{clean_dryer_id}_{amount}.{ext}"'
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response