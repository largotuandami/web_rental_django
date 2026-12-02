from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.utils import timezone
from django.urls import reverse
import json

from .admin import BikeAdmin, PowerSavingConfigAdmin
from .models import BankAccountConfig, DAILY_RENTAL_LIMIT_SECONDS, Bike, Geofence, GeofenceEvent, PaymentLog, PowerSavingConfig
from .views import _available_qr_packages, _decode_vietqr_data_url, rental_duration_for_amount


class DailyRentalLimitTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")

    def test_rental_time_is_capped_at_90_minutes_per_day(self):
        self.assertEqual(self.bike.add_rental_time(60 * 60), 60 * 60)
        self.assertEqual(self.bike.add_rental_time(60 * 60), 30 * 60)
        self.assertEqual(self.bike.add_rental_time(60), 0)
        self.assertEqual(self.bike.daily_rental_seconds, DAILY_RENTAL_LIMIT_SECONDS)
        self.assertEqual(self.bike.remaining_daily_minutes(), 0)

    def test_daily_limit_resets_on_the_next_day(self):
        self.bike.daily_rental_date = timezone.localdate() - timedelta(days=1)
        self.bike.daily_rental_seconds = DAILY_RENTAL_LIMIT_SECONDS
        self.bike.save()

        self.assertEqual(self.bike.remaining_daily_minutes(), 90)

    def test_qr_packages_follow_remaining_daily_minutes(self):
        self.assertEqual(_available_qr_packages(90), ((10, 20000), (20, 40000), (30, 60000)))
        self.assertEqual(_available_qr_packages(25), ((10, 20000), (20, 40000)))
        self.assertEqual(_available_qr_packages(15), ((10, 20000),))
        self.assertEqual(_available_qr_packages(9), ())

    def test_rental_duration_uses_two_thousand_dong_per_minute(self):
        self.assertEqual(rental_duration_for_amount(6000), 3 * 60)
        self.assertEqual(rental_duration_for_amount(12000), 6 * 60)
        self.assertEqual(rental_duration_for_amount(20000), 10 * 60)
        self.assertEqual(rental_duration_for_amount(6500), 0)


class PaymentOutboxTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")
        PowerSavingConfig.objects.filter(is_active=True).update(
            auto_light_night_only=False
        )

    def post_payment(self, external_id="bank-transfer-123"):
        return self.client.post(
            reverse("payment_webhook"),
            data=json.dumps({
                "id": external_id,
                "transferAmount": 20000,
                "content": "THUEXE BIKE01",
            }),
            content_type="application/json",
        )

    def test_duplicate_webhook_does_not_add_time_twice(self):
        first = self.post_payment()
        second = self.post_payment()

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.json()["duplicate"], True)
        self.assertEqual(PaymentLog.objects.count(), 1)
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "UNLOCK")
        self.assertEqual(PaymentLog.objects.get().duration_sec, 600)

    def test_sync_keeps_command_until_ack_and_ack_clears_exact_command(self):
        self.post_payment()
        self.bike.refresh_from_db()
        command_id = self.bike.pending_command_id

        first_sync = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        )
        self.bike.refresh_from_db()
        self.assertEqual(first_sync.json()["command"], "UNLOCK")
        self.assertEqual(self.bike.pending_command, "UNLOCK")

        ack = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"ack": command_id},
        )
        self.bike.refresh_from_db()
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(self.bike.pending_command, "")
        self.assertEqual(self.bike.pending_command_id, "")
        ack_payload = ack.json()
        self.assertTrue(ack_payload["is_rented"])
        self.assertGreater(ack_payload["remaining_seconds"], 0)
        self.assertTrue(ack_payload["light_enabled"])
        self.assertTrue(ack_payload["geofence_inside"])
        self.assertGreater(ack_payload["server_epoch"], 1700000000)

    def test_stale_ack_does_not_clear_newer_payment_command(self):
        self.post_payment("bank-transfer-1")
        self.bike.refresh_from_db()
        first_cmd_id = self.bike.pending_command_id

        self.post_payment("bank-transfer-2")
        self.bike.refresh_from_db()
        second_cmd_id = self.bike.pending_command_id
        self.assertNotEqual(first_cmd_id, second_cmd_id)

        stale_ack = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"ack": first_cmd_id},
        )
        self.bike.refresh_from_db()
        self.assertEqual(stale_ack.json()["command"], "UNLOCK")
        self.assertEqual(stale_ack.json()["command_id"], second_cmd_id)
        self.assertEqual(self.bike.pending_command, "UNLOCK")
        self.assertEqual(self.bike.pending_command_id, second_cmd_id)

    def test_sync_auto_heals_missing_command_id(self):
        self.bike.pending_command = "LOCK"
        self.bike.pending_command_id = ""
        self.bike.save()

        resp = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id]))
        payload = resp.json()
        self.assertEqual(payload["command"], "LOCK")
        self.assertTrue(payload["command_id"])

        ack = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"ack": payload["command_id"]},
        )
        self.bike.refresh_from_db()
        self.assertEqual(ack.json()["command"], "NONE")
        self.assertEqual(self.bike.pending_command, "")
        self.assertEqual(self.bike.pending_command_id, "")


class AdminCommandAckTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")
        self.admin = BikeAdmin(Bike, AdminSite())
        self.factory = RequestFactory()

    def _admin_request(self):
        request = self.factory.post("/admin/lottery/bike/")
        request.session = self.client.session
        request._messages = FallbackStorage(request)
        return request

    def test_admin_actions_generate_command_id_and_can_be_acked(self):
        qs = Bike.objects.filter(pk=self.bike.pk)
        req = self._admin_request()

        for action, expected_cmd in (
            (self.admin.unlock_5_mins, "UNLOCK"),
            (self.admin.turn_lights_off, "LIGHT_OFF"),
            (self.admin.turn_lights_on, "LIGHT_ON"),
            (self.admin.beep_find_bike, "FIND"),
            (self.admin.silence_find_bike, "SILENCE"),
            (self.admin.lock_bikes_now, "LOCK"),
        ):
            action(req, qs)
            self.bike.refresh_from_db()
            self.assertEqual(self.bike.pending_command, expected_cmd)
            self.assertTrue(self.bike.pending_command_id)

            cmd_id = self.bike.pending_command_id
            ack = self.client.get(
                reverse("esp32_sync_api", args=[self.bike.bike_id]),
                {"ack": cmd_id},
            )
            self.bike.refresh_from_db()
            self.assertEqual(ack.status_code, 200)
            self.assertEqual(self.bike.pending_command, "")
            self.assertEqual(self.bike.pending_command_id, "")

    def test_light_and_find_actions_do_not_overwrite_pending_unlock(self):
        qs = Bike.objects.filter(pk=self.bike.pk)
        req = self._admin_request()

        self.admin.unlock_5_mins(req, qs)
        self.bike.refresh_from_db()
        unlock_cmd_id = self.bike.pending_command_id

        self.admin.turn_lights_off(req, qs)
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "UNLOCK")
        self.assertEqual(self.bike.pending_command_id, unlock_cmd_id)
        self.assertFalse(self.bike.light_enabled)

        self.admin.beep_find_bike(req, qs)
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "UNLOCK")
        self.assertEqual(self.bike.pending_command_id, unlock_cmd_id)

        sync = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id]))
        self.assertEqual(sync.json()["command"], "UNLOCK")
        self.assertFalse(sync.json()["light_enabled"])


class VietQrPngExtractionTests(TestCase):
    def test_decodes_real_png_bytes_from_vietqr_generate_data_url(self):
        import base64
        sample_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        b64 = base64.b64encode(sample_png).decode("ascii")

        extracted, content_type = _decode_vietqr_data_url(f"data:image/png;base64,{b64}")
        self.assertEqual(content_type, "image/png")
        self.assertEqual(extracted, sample_png)


class BankAccountConfigTests(TestCase):
    def test_switching_bank_auto_updates_bin_and_keeps_single_active(self):
        first = BankAccountConfig.objects.create(
            bank_code="TPB",
            account_no="37312101986",
            account_name="do ngoc tuan",
            is_active=True,
        )
        self.assertEqual(first.acq_id, 970423)
        self.assertEqual(first.account_name, "DO NGOC TUAN")

        second = BankAccountConfig.objects.create(
            bank_code="VCB",
            account_no="0123456789",
            account_name="nguyen van a",
            is_active=True,
        )
        first.refresh_from_db()
        self.assertFalse(first.is_active)
        self.assertTrue(second.is_active)
        self.assertEqual(second.acq_id, 970436)
        self.assertEqual(BankAccountConfig.get_active().pk, second.pk)

    def test_rent_page_qr_url_updates_when_bank_account_changes(self):
        bike = Bike.objects.create(bike_id="BIKE_01")
        cfg = BankAccountConfig.get_active()
        html1 = self.client.get(reverse("rent_bike", args=[bike.bike_id])).content.decode()
        self.assertIn(f"v={cfg.qr_version()}", html1)

        new_cfg = BankAccountConfig.objects.create(
            bank_code="MB",
            account_no="999988887777",
            account_name="TRAN VAN B",
            is_active=True,
        )
        html2 = self.client.get(reverse("rent_bike", args=[bike.bike_id])).content.decode()
        self.assertIn(f"v={new_cfg.qr_version()}", html2)
        self.assertNotEqual(cfg.qr_version(), new_cfg.qr_version())


class LocalTimezoneFormattingTests(TestCase):
    def test_geofence_gps_and_payment_strings_use_vietnam_localtime(self):
        utc_dt = datetime(2026, 11, 27, 14, 15, tzinfo=dt_timezone.utc)  # 21:15 Asia/Ho_Chi_Minh
        bike = Bike.objects.create(
            bike_id="BIKE_01",
            latitude=21.0,
            longitude=105.8,
            last_gps_at=utc_dt,
        )
        event = GeofenceEvent.objects.create(
            bike=bike, latitude=21.0, longitude=105.8, is_inside=False
        )
        GeofenceEvent.objects.filter(pk=event.pk).update(created_at=utc_dt)
        event.refresh_from_db()

        payment = PaymentLog.objects.create(
            bike=bike, amount=20000, duration_sec=600, content="THUEXE BIKE01"
        )
        PaymentLog.objects.filter(pk=payment.pk).update(created_at=utc_dt)
        payment.refresh_from_db()

        admin_obj = BikeAdmin(Bike, AdminSite())
        self.assertIn("27/11 21:15", admin_obj.gps_location(bike))
        self.assertIn("27/11 21:15", str(event))
        self.assertIn("21:15 27/11", str(payment))


class PowerSavingAndCombinedSyncTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")
        Geofence.objects.all().delete()
        self.geofence = Geofence.objects.create(
            name="Ho Test",
            polygon=[[21.0, 105.0], [21.0, 106.0], [22.0, 106.0], [22.0, 105.0]],
            is_active=True,
        )

    def test_night_sleep_schedule_handles_overnight_and_opening_cap(self):
        cfg = PowerSavingConfig(
            night_sleep_enabled=True,
            sleep_start_time=time(23, 0),
            sleep_end_time=time(6, 0),
            wake_interval_minutes=30,
        )
        # 23:10 VN (16:10 UTC) -> trong khung ngủ đêm, giới hạn chu kỳ 30 phút = 1800s
        at_2310 = datetime(2026, 11, 30, 16, 10, tzinfo=dt_timezone.utc)
        self.assertEqual(cfg.compute_night_sleep_seconds(at_2310), 1800)

        # 05:45 VN (22:45 UTC hôm trước) -> chỉ còn 15 phút tới giờ mở cửa 06:00 = 900s
        at_0545 = datetime(2026, 11, 30, 22, 45, tzinfo=dt_timezone.utc)
        self.assertEqual(cfg.compute_night_sleep_seconds(at_0545), 900)

        # 10:00 VN (03:00 UTC) -> ban ngày -> 0s
        at_1000 = datetime(2026, 11, 30, 3, 0, tzinfo=dt_timezone.utc)
        self.assertEqual(cfg.compute_night_sleep_seconds(at_1000), 0)

        # Tắt chế độ ngủ đêm -> luôn trả 0
        cfg.night_sleep_enabled = False
        self.assertEqual(cfg.compute_night_sleep_seconds(at_2310), 0)

    def test_sync_api_accepts_combined_gps_and_returns_power_fields(self):
        PowerSavingConfig.objects.all().delete()
        PowerSavingConfig.objects.create(
            name="Test không ngủ",
            is_active=True,
            night_sleep_enabled=False,
            idle_sync_interval=10,
            rented_sync_interval=15,
            force_gps_when_locked=False,
        )

        # Gửi GPS ngoài vùng trong cùng request /api/sync/
        resp = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"lat": "20.500000", "lon": "105.500000"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["gps_updated"])
        self.assertFalse(data["geofence_inside"])
        self.assertEqual(data["sync_interval"], 10)
        self.assertFalse(data["gps_enabled"])
        self.assertEqual(data["sleep_seconds"], 0)
        self.assertEqual(GeofenceEvent.objects.filter(bike=self.bike, is_inside=False).count(), 1)

        # Khi xe đang thuê -> sync_interval đổi sang 15s, gps_enabled=True, sleep_seconds=0
        self.bike.add_rental_time(600)
        resp_rented = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"lat": "21.500000", "lon": "105.500000"},
        )
        data_rented = resp_rented.json()
        self.assertTrue(data_rented["is_rented"])
        self.assertTrue(data_rented["geofence_inside"])
        self.assertEqual(data_rented["sync_interval"], 15)
        self.assertTrue(data_rented["gps_enabled"])
        self.assertEqual(data_rented["sleep_seconds"], 0)

    def test_multiple_sleep_presets_apply_single_active_config_to_all_bikes(self):
        PowerSavingConfig.objects.all().delete()
        bike2 = Bike.objects.create(bike_id="BIKE_02")

        preset_normal = PowerSavingConfig.objects.create(
            name="Ngày thường",
            is_active=True,
            night_sleep_enabled=True,
            sleep_start_time=time(23, 0),
            sleep_end_time=time(6, 0),
            wake_interval_minutes=30,
            idle_sync_interval=10,
        )
        preset_rain = PowerSavingConfig.objects.create(
            name="Trời mưa",
            is_active=False,
            night_sleep_enabled=True,
            sleep_start_time=time(0, 0),
            sleep_end_time=time(23, 59),
            wake_interval_minutes=60,
            idle_sync_interval=20,
        )

        # Đang áp dụng preset_normal; preset_rain là dự phòng nên không ghi đè
        self.assertEqual(PowerSavingConfig.get_active().pk, preset_normal.pk)

        # Dùng Admin action áp dụng preset_rain cho tất cả các xe
        admin_obj = PowerSavingConfigAdmin(PowerSavingConfig, AdminSite())
        req = RequestFactory().post("/admin/lottery/powersavingconfig/")
        req.session = {}
        req._messages = FallbackStorage(req)

        # Chọn nhiều hơn 1 bản ghi sẽ bị từ chối, không đổi cấu hình đang chạy
        admin_obj.apply_to_all_bikes(req, PowerSavingConfig.objects.all())
        preset_normal.refresh_from_db()
        preset_rain.refresh_from_db()
        self.assertTrue(preset_normal.is_active)
        self.assertFalse(preset_rain.is_active)

        # Chọn đúng 1 bản ghi (preset_rain) -> tự tắt preset_normal và áp cho mọi xe
        admin_obj.apply_to_all_bikes(
            req, PowerSavingConfig.objects.filter(pk=preset_rain.pk)
        )
        preset_normal.refresh_from_db()
        preset_rain.refresh_from_db()
        self.assertFalse(preset_normal.is_active)
        self.assertTrue(preset_rain.is_active)
        self.assertEqual(PowerSavingConfig.get_active().pk, preset_rain.pk)

        # Cả BIKE_01 lẫn BIKE_02 đều nhận đúng cấu hình mới (idle_sync_interval=20)
        for bike in (self.bike, bike2):
            resp = self.client.get(reverse("esp32_sync_api", args=[bike.bike_id]))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["sync_interval"], 20)

        # Ngưng áp dụng tất cả lịch ngủ -> tất cả xe nhận sleep_seconds=0
        admin_obj.disable_all_sleep_configs(req, PowerSavingConfig.objects.all())
        self.assertFalse(PowerSavingConfig.objects.filter(is_active=True).exists())
        self.assertFalse(PowerSavingConfig.get_active().night_sleep_enabled)
        for bike in (self.bike, bike2):
            resp = self.client.get(reverse("esp32_sync_api", args=[bike.bike_id]))
            self.assertEqual(resp.json()["sleep_seconds"], 0)

    def test_adaptive_qr_polling_continuous_night_sleep_and_auto_light_policy(self):
        PowerSavingConfig.objects.all().delete()
        cfg = PowerSavingConfig.objects.create(
            name="Tối ưu VBAT",
            is_active=True,
            night_sleep_enabled=True,
            sleep_start_time=time(23, 0),
            sleep_end_time=time(6, 0),
            wake_interval_minutes=0,  # Ngủ liền tới giờ mở cửa
            idle_sync_interval=45,
            rented_sync_interval=15,
            qr_boost_enabled=True,
            qr_boost_sync_interval=6,
            qr_boost_duration_seconds=240,
            parked_gps_interval_minutes=0,
            auto_light_night_only=True,
            auto_light_start_time=time(17, 30),
            auto_light_end_time=time(6, 0),
        )

        # 1. Ngủ liền mạch từ 23:00 VN (16:00 UTC) đến 06:00 VN hôm sau = 7 giờ = 25200s
        at_2300 = datetime(2026, 12, 1, 16, 0, tzinfo=dt_timezone.utc)
        sleep_sec, wake_epoch = cfg.compute_night_sleep_window(at_2300)
        self.assertEqual(sleep_sec, 7 * 3600)
        self.assertEqual(wake_epoch, int(at_2300.timestamp()) + 7 * 3600)

        # 2. Tự bật đèn: 10:00 VN (03:00 UTC) -> False; 18:00 VN (11:00 UTC) -> True; 05:30 VN -> True
        at_1000 = datetime(2026, 12, 2, 3, 0, tzinfo=dt_timezone.utc)
        at_1800 = datetime(2026, 12, 2, 11, 0, tzinfo=dt_timezone.utc)
        at_0530 = datetime(2026, 12, 1, 22, 30, tzinfo=dt_timezone.utc)
        self.assertFalse(cfg.should_auto_enable_light(at_1000))
        self.assertTrue(cfg.should_auto_enable_light(at_1800))
        self.assertTrue(cfg.should_auto_enable_light(at_0530))

        # 3. Adaptive Polling theo hành vi khách mở trang QR
        # Lúc chưa ai mở QR -> idle_sync_interval = 45s, qr_boost_active = False
        sync_idle = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_idle["sync_interval"], 45)
        self.assertFalse(sync_idle["qr_boost_active"])
        self.assertEqual(sync_idle["parked_gps_interval"], 0)

        # Khách mở trang quét mã QR -> tự chuyển sang chế độ phản hồi nhanh 6s
        rent_resp = self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        self.assertEqual(rent_resp.status_code, 200)
        sync_boost = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_boost["sync_interval"], 6)
        self.assertTrue(sync_boost["qr_boost_active"])

        # Quá 240 giây sau khi mở QR -> tự giãn lại về 45s
        Bike.objects.filter(pk=self.bike.pk).update(
            last_qr_viewed_at=timezone.now() - timedelta(seconds=300)
        )
        sync_after = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_after["sync_interval"], 45)
        self.assertFalse(sync_after["qr_boost_active"])

        # 4. Admin bấm bật đèn / mở trang quản lý xe -> tự bật nhịp nhanh 6s (kể cả khi đang thuê)
        admin_obj = BikeAdmin(Bike, AdminSite())
        req = RequestFactory().post("/admin/lottery/bike/")
        req.session = {}
        req._messages = FallbackStorage(req)
        admin_obj.turn_lights_on(req, Bike.objects.filter(pk=self.bike.pk))
        sync_light = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_light["command"], "LIGHT_ON")
        self.assertEqual(sync_light["sync_interval"], 6)
        self.assertTrue(sync_light["qr_boost_active"])

        # Khi đang thuê mà vừa thao tác Admin -> vẫn rút xuống 6s; hết cửa sổ boost -> về 15s
        self.bike.add_rental_time(600)
        sync_rented_boost = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        ).json()
        self.assertEqual(sync_rented_boost["sync_interval"], 6)
        self.assertTrue(sync_rented_boost["qr_boost_active"])

        Bike.objects.filter(pk=self.bike.pk).update(
            last_qr_viewed_at=timezone.now() - timedelta(seconds=300)
        )
        sync_rented_normal = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        ).json()
        self.assertEqual(sync_rented_normal["sync_interval"], 15)
        self.assertFalse(sync_rented_normal["qr_boost_active"])

        # Mở trang danh sách Bike trong Admin -> tự đánh thức chế độ đồng bộ nhanh
        admin_obj._activate_admin_fast_sync()
        sync_admin_open = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        ).json()
        self.assertEqual(sync_admin_open["sync_interval"], 6)
        self.assertTrue(sync_admin_open["qr_boost_active"])

    def test_bike_last_seen_and_admin_connection_status_badges(self):
        PowerSavingConfig.objects.all().delete()
        cfg = PowerSavingConfig.objects.create(
            name="Test kết nối",
            is_active=True,
            night_sleep_enabled=True,
            sleep_start_time=time(23, 0),
            sleep_end_time=time(6, 0),
            wake_interval_minutes=0,
            idle_sync_interval=45,
            rented_sync_interval=15,
        )
        admin_obj = BikeAdmin(Bike, AdminSite())

        # Chưa từng sync -> Chưa kết nối
        self.assertIn("Chưa kết nối", admin_obj.connection_status(self.bike, power_cfg=cfg))

        # Gọi /api/sync/ -> cập nhật last_seen_at và báo Online
        resp = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id]))
        self.assertEqual(resp.status_code, 200)
        self.bike.refresh_from_db()
        self.assertIsNotNone(self.bike.last_seen_at)
        self.assertIn("Online", admin_obj.connection_status(self.bike, power_cfg=cfg))

        # Ban đêm (23:30 VN = 16:30 UTC) quá ngưỡng online khi xe khóa -> Đang ngủ đêm
        at_2330 = datetime(2026, 12, 2, 16, 30, tzinfo=dt_timezone.utc)
        self.bike.last_seen_at = at_2330 - timedelta(minutes=25)
        self.assertIn(
            "Đang ngủ đêm",
            admin_obj.connection_status(self.bike, now=at_2330, power_cfg=cfg),
        )

        # Ban ngày (10:00 VN = 03:00 UTC) quá ngưỡng online -> Mất kết nối
        at_1000 = datetime(2026, 12, 2, 3, 0, tzinfo=dt_timezone.utc)
        self.bike.last_seen_at = at_1000 - timedelta(minutes=10)
        self.assertIn(
            "Mất kết nối",
            admin_obj.connection_status(self.bike, now=at_1000, power_cfg=cfg),
        )
