from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse
import json

from .admin import BikeAdmin, DryerAdmin, PowerSavingConfigAdmin
from .models import (
    BankAccountConfig,
    DAILY_RENTAL_LIMIT_SECONDS,
    Bike,
    Dryer,
    DryerPackage,
    DryerPaymentLog,
    Geofence,
    GeofenceEvent,
    PaymentLog,
    PowerSavingConfig,
)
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


@override_settings(SEPAY_API_KEY="test-sepay-secret-key")
class PaymentOutboxTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")
        PowerSavingConfig.objects.filter(is_active=True).update(
            auto_light_night_only=False
        )

    def post_payment(
        self,
        external_id="bank-transfer-123",
        auth_header="Apikey test-sepay-secret-key",
        extra_payload=None,
        omit_keys=(),
    ):
        payload = {
            "id": external_id,
            "transferAmount": 20000,
            "content": "THUEXE BIKE01",
            "transferType": "in",
            "accountNumber": BankAccountConfig.get_active().account_no,
        }
        if extra_payload:
            payload.update(extra_payload)
        for key in omit_keys:
            payload.pop(key, None)
        headers = {}
        if auth_header is not None:
            headers["HTTP_AUTHORIZATION"] = auth_header
        return self.client.post(
            reverse("payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
            **headers,
        )

    def test_webhook_rejects_missing_or_invalid_api_key(self):
        for bad_header in (None, "", "Apikey wrong-key", "Bearer test-sepay-secret-key"):
            resp = self.post_payment(
                external_id=f"unauth-{bad_header}",
                auth_header=bad_header,
            )
            self.assertEqual(resp.status_code, 401)

        self.assertEqual(PaymentLog.objects.count(), 0)
        self.bike.refresh_from_db()
        self.assertFalse(self.bike.is_rented)
        self.assertEqual(self.bike.pending_command, "")

    def test_webhook_fails_closed_when_api_key_not_configured(self):
        for bad_cfg in ("", "changeme", "short123", "replace-with-your-sepay-webhook-api-key"):
            with override_settings(SEPAY_API_KEY=bad_cfg):
                resp = self.post_payment(
                    external_id=f"unconfigured-{bad_cfg}",
                    auth_header=f"Apikey {bad_cfg}" if bad_cfg else "Apikey anything",
                )
                self.assertEqual(resp.status_code, 503)
        self.assertEqual(PaymentLog.objects.count(), 0)
        self.bike.refresh_from_db()
        self.assertFalse(self.bike.is_rented)

    def test_webhook_ignores_outgoing_transfer_account_mismatch_and_non_dict_json(self):
        BankAccountConfig.objects.create(
            bank_code="TPB",
            account_no="37312101986",
            account_name="DO NGOC TUAN",
            is_active=True,
        )
        out_resp = self.post_payment(
            external_id="outgoing-1",
            extra_payload={"transferType": "out"},
        )
        self.assertEqual(out_resp.status_code, 200)
        self.assertEqual(PaymentLog.objects.count(), 0)

        missing_type_resp = self.post_payment(
            external_id="missing-type-1",
            omit_keys=("transferType",),
        )
        self.assertEqual(missing_type_resp.status_code, 200)
        self.assertEqual(PaymentLog.objects.count(), 0)

        missing_acct_resp = self.post_payment(
            external_id="missing-acct-1",
            omit_keys=("accountNumber",),
        )
        self.assertEqual(missing_acct_resp.status_code, 200)
        self.assertEqual(PaymentLog.objects.count(), 0)

        empty_acct_resp = self.post_payment(
            external_id="empty-acct-1",
            extra_payload={"accountNumber": ""},
        )
        self.assertEqual(empty_acct_resp.status_code, 200)
        self.assertEqual(PaymentLog.objects.count(), 0)

        mismatch_resp = self.post_payment(
            external_id="wrong-acct-1",
            extra_payload={"accountNumber": "99999999999"},
        )
        self.assertEqual(mismatch_resp.status_code, 200)
        self.assertEqual(PaymentLog.objects.count(), 0)

        non_dict = self.client.post(
            reverse("payment_webhook"),
            data=json.dumps(["not", "an", "object"]),
            content_type="application/json",
            HTTP_AUTHORIZATION="Apikey test-sepay-secret-key",
        )
        self.assertEqual(non_dict.status_code, 400)
        self.bike.refresh_from_db()
        self.assertFalse(self.bike.is_rented)

    def test_production_secret_key_validator_rejects_weak_and_placeholder_keys(self):
        from DjangoProject.settings import _is_weak_production_secret_key

        for weak in (
            "",
            "changeme",
            "short-random-key",
            "a" * 64,
            "django-insecure-" + "xY9z" * 15,
            "replace-with-" + "aB3cD4eF5g" * 5,
        ):
            self.assertTrue(_is_weak_production_secret_key(weak), msg=weak)

        strong_key = "k9P2mX7qR4vL8nT1wZ6cB3fH5jD0sG2yU8eA4iO7pM1rN6tV9xW3"
        self.assertFalse(_is_weak_production_secret_key(strong_key))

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

        # 4. Admin bấm bật đèn / mở trang quản lý xe khi xe đang khóa -> tự bật nhịp nhanh 6s
        admin_obj = BikeAdmin(Bike, AdminSite())
        req = RequestFactory().post("/admin/lottery/bike/")
        req.session = {}
        req._messages = FallbackStorage(req)
        admin_obj.turn_lights_on(req, Bike.objects.filter(pk=self.bike.pk))
        sync_light = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_light["command"], "LIGHT_ON")
        self.assertEqual(sync_light["sync_interval"], 6)
        self.assertTrue(sync_light["qr_boost_active"])

        # Mở trang danh sách Bike trong Admin khi xe đang khóa -> tự đánh thức chế độ đồng bộ nhanh
        Bike.objects.filter(pk=self.bike.pk).update(
            last_qr_viewed_at=timezone.now() - timedelta(seconds=300)
        )
        admin_obj._activate_admin_fast_sync()
        sync_admin_open = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        ).json()
        self.assertEqual(sync_admin_open["sync_interval"], 6)
        self.assertTrue(sync_admin_open["qr_boost_active"])

        # Ngay khi xe chuyển sang trạng thái đang thuê (is_rented=True) -> QR Boost tự tắt ngay về 15s
        self.bike.add_rental_time(600)
        sync_rented = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id])
        ).json()
        self.assertTrue(sync_rented["is_rented"])
        self.assertEqual(sync_rented["sync_interval"], 15)
        self.assertFalse(sync_rented["qr_boost_active"])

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


@override_settings(SEPAY_API_KEY="test-sepay-secret-key")
class QrPingLightBlinkTests(TestCase):
    def setUp(self):
        self.bike = Bike.objects.create(bike_id="BIKE_01")
        Geofence.objects.all().delete()
        Geofence.objects.create(
            name="Ho Test",
            polygon=[[21.0, 105.0], [21.0, 106.0], [22.0, 106.0], [22.0, 105.0]],
            is_active=True,
        )

    def test_rent_page_queues_qr_ping_with_cooldown_and_ack(self):
        resp = self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        self.assertEqual(resp.status_code, 200)

        sync1 = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync1["command"], "QR_PING")
        self.assertEqual(sync1["blink_count"], 3)
        cmd_id_1 = sync1["command_id"]
        self.assertTrue(cmd_id_1)

        # Reload trong lúc đang cooldown 60s -> không sinh command_id mới
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command_id, cmd_id_1)

        # ESP32 gửi ACK -> xóa QR_PING
        ack = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"ack": cmd_id_1},
        ).json()
        self.assertEqual(ack["command"], "NONE")
        self.assertEqual(ack["blink_count"], 0)

        # Reload ngay sau ACK (vẫn trong cooldown 60s) -> không xếp lại QR_PING
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        sync_cooldown = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync_cooldown["command"], "NONE")

        # Sau khi hết cooldown 60s -> xếp QR_PING mới
        Bike.objects.filter(pk=self.bike.pk).update(
            last_qr_ping_at=timezone.now() - timedelta(seconds=65)
        )
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        sync2 = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(sync2["command"], "QR_PING")
        self.assertNotEqual(sync2["command_id"], cmd_id_1)

    def test_qr_ping_does_not_overwrite_unlock_or_lock_and_skips_rented_or_head(self):
        # HEAD request không kích hoạt QR_PING
        self.client.head(reverse("rent_bike", args=[self.bike.bike_id]))
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "")

        # Không ghi đè UNLOCK hay LOCK đang chờ
        for critical_cmd in ("UNLOCK", "LOCK"):
            Bike.objects.filter(pk=self.bike.pk).update(
                pending_command=critical_cmd,
                pending_command_id=f"cmd-{critical_cmd}",
                last_qr_ping_at=None,
            )
            self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
            self.bike.refresh_from_db()
            self.assertEqual(self.bike.pending_command, critical_cmd)
            self.assertEqual(self.bike.pending_command_id, f"cmd-{critical_cmd}")

        # Không xếp QR_PING khi xe đang có khách thuê
        Bike.objects.filter(pk=self.bike.pk).update(
            pending_command="",
            pending_command_id="",
            last_qr_ping_at=None,
        )
        self.bike.refresh_from_db()
        self.bike.add_rental_time(600)
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "")

    def test_qr_ping_expires_on_ttl_or_geofence_and_unlock_overrides_it(self):
        # Quá hạn TTL (>120s) -> sync tự dọn QR_PING cũ
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        Bike.objects.filter(pk=self.bike.pk).update(
            last_qr_ping_at=timezone.now() - timedelta(seconds=180)
        )
        expired_sync = self.client.get(reverse("esp32_sync_api", args=[self.bike.bike_id])).json()
        self.assertEqual(expired_sync["command"], "NONE")

        # GPS mới ngoài vùng an toàn -> tự hủy QR_PING
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        outside_sync = self.client.get(
            reverse("esp32_sync_api", args=[self.bike.bike_id]),
            {"lat": "20.500000", "lon": "105.500000"},
        ).json()
        self.assertFalse(outside_sync["geofence_inside"])
        self.assertEqual(outside_sync["command"], "NONE")

        # Quay lại trong vùng -> QR_PING được xếp, rồi thanh toán UNLOCK ghi đè sạch QR_PING
        Bike.objects.filter(pk=self.bike.pk).update(
            geofence_inside=True,
            last_qr_ping_at=None,
        )
        self.client.get(reverse("rent_bike", args=[self.bike.bike_id]))
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "QR_PING")

        pay_resp = self.client.post(
            reverse("payment_webhook"),
            data=json.dumps({
                "id": "pay-over-qr-ping",
                "transferAmount": 20000,
                "content": "THUEXE BIKE01",
                "transferType": "in",
                "accountNumber": BankAccountConfig.get_active().account_no,
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION="Apikey test-sepay-secret-key",
        )
        self.assertEqual(pay_resp.status_code, 200)
        self.bike.refresh_from_db()
        self.assertEqual(self.bike.pending_command, "UNLOCK")


@override_settings(SEPAY_API_KEY="test-sepay-secret-key")
class DryerServiceTests(TestCase):
    def setUp(self):
        self.dryer, _ = Dryer.objects.get_or_create(
            dryer_id="DRYER_01",
            defaults={
                "name": "Máy sấy Toshiba TD-80SEV #01",
                "model_name": "Toshiba TD-80SEV (7kg · Thông hơi)",
                "power_buffer_minutes": 3,
                "is_active": True,
            },
        )
        self.dryer.power_end_time = None
        self.dryer.pending_command = ""
        self.dryer.pending_duration = 0
        self.dryer.pending_command_id = ""
        self.dryer.last_qr_viewed_at = None
        self.dryer.last_seen_at = None
        self.dryer.is_active = True
        self.dryer.power_buffer_minutes = 3
        self.dryer.save()

        self.pkg_30 = DryerPackage.objects.filter(price=15000, is_active=True).first()
        self.pkg_60 = DryerPackage.objects.filter(price=25000, is_active=True).first()

    def post_dryer_payment(
        self,
        amount=15000,
        content="SAYDO DRYER01",
        external_id="dryer-tx-1",
        auth_header="Apikey test-sepay-secret-key",
        extra_payload=None,
    ):
        payload = {
            "id": external_id,
            "transferAmount": amount,
            "content": content,
            "transferType": "in",
            "accountNumber": BankAccountConfig.get_active().account_no,
        }
        if extra_payload:
            payload.update(extra_payload)
        headers = {}
        if auth_header is not None:
            headers["HTTP_AUTHORIZATION"] = auth_header
        return self.client.post(
            reverse("payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
            **headers,
        )

    def test_seeded_dryer_and_packages_render_page_and_switch_packages(self):
        self.assertIsNotNone(self.pkg_30)
        self.assertIsNotNone(self.pkg_60)

        resp = self.client.get(reverse("rent_dryer", args=[self.dryer.dryer_id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Toshiba TD-80SEV", html)
        self.assertIn("SAYDO DRYER01", html)
        self.assertIn("15.000đ", html)
        self.assertIn("25.000đ", html)
        self.assertIn("35.000đ", html)

        # Chọn gói 60 phút theo ?pkg=...
        resp_60 = self.client.get(
            reverse("rent_dryer", args=[self.dryer.dryer_id]),
            {"pkg": self.pkg_60.pk},
        )
        self.assertEqual(resp_60.status_code, 200)
        self.assertIn("amount=25000", resp_60.content.decode("utf-8"))

        # Máy không tồn tại -> 404
        self.assertEqual(
            self.client.get(reverse("rent_dryer", args=["DRYER_999"])).status_code,
            404,
        )

        # Máy bảo trì -> thông báo bảo trì
        self.dryer.is_active = False
        self.dryer.save(update_fields=("is_active",))
        maint_resp = self.client.get(reverse("rent_dryer", args=[self.dryer.dryer_id]))
        self.assertEqual(maint_resp.status_code, 200)
        self.assertIn("bảo trì", maint_resp.content.decode("utf-8"))

    def test_dryer_payment_webhook_buffer_topup_idempotency_and_security(self):
        # 1. Sai API key -> 401
        unauth = self.post_dryer_payment(auth_header="Apikey wrong-key")
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(DryerPaymentLog.objects.count(), 0)

        # 2. Sai số tiền không khớp gói nào -> bỏ qua
        wrong_amt = self.post_dryer_payment(amount=12345, external_id="dryer-wrong-amt")
        self.assertEqual(wrong_amt.status_code, 200)
        self.assertEqual(DryerPaymentLog.objects.count(), 0)

        # 3. Giao dịch ra (out) -> bỏ qua
        outgoing = self.post_dryer_payment(
            external_id="dryer-out",
            extra_payload={"transferType": "out"},
        )
        self.assertEqual(outgoing.status_code, 200)
        self.assertEqual(DryerPaymentLog.objects.count(), 0)

        # 4. Thanh toán hợp lệ 15.000đ (gói 30p + 3p đệm = 33p = 1980s)
        ok = self.post_dryer_payment(amount=15000, external_id="dryer-ok-1")
        self.assertEqual(ok.status_code, 200)
        data = ok.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["dryer"], "DRYER_01")
        self.assertEqual(data["added_sec"], 33 * 60)
        self.assertTrue(data["command_id"])
        self.assertEqual(DryerPaymentLog.objects.count(), 1)

        self.dryer.refresh_from_db()
        self.assertTrue(self.dryer.is_powered)
        self.assertEqual(self.dryer.pending_command, "POWER_ON")
        self.assertEqual(self.dryer.pending_duration, 33 * 60)

        # 5. Webhook trùng external_id -> idempotent, không cộng thêm giây
        dup = self.post_dryer_payment(amount=15000, external_id="dryer-ok-1")
        self.assertEqual(dup.status_code, 200)
        self.assertTrue(dup.json()["duplicate"])
        self.assertEqual(dup.json()["added_sec"], 0)
        self.assertEqual(DryerPaymentLog.objects.count(), 1)

        # 6. Khách mua thêm gói 60p (25.000đ) khi máy đang bật -> cộng đúng 60p (không lặp phút đệm)
        topup = self.post_dryer_payment(amount=25000, external_id="dryer-ok-2")
        self.assertEqual(topup.status_code, 200)
        self.assertEqual(topup.json()["added_sec"], 60 * 60)
        self.dryer.refresh_from_db()
        self.assertEqual(self.dryer.pending_duration, (33 + 60) * 60)
        self.assertEqual(DryerPaymentLog.objects.count(), 2)

    def test_dryer_sync_ack_adaptive_polling_and_status_api(self):
        # Khi rảnh chưa mở QR -> sync_interval = 20s
        idle_sync = self.client.get(reverse("dryer_sync_api", args=[self.dryer.dryer_id])).json()
        self.assertEqual(idle_sync["command"], "NONE")
        self.assertFalse(idle_sync["is_powered"])
        self.assertEqual(idle_sync["sync_interval"], 20)
        self.assertFalse(idle_sync["qr_boost_active"])

        # Khách mở trang QR -> chuyển nhanh 5s
        self.client.get(reverse("rent_dryer", args=[self.dryer.dryer_id]))
        boost_sync = self.client.get(reverse("dryer_sync_api", args=[self.dryer.dryer_id])).json()
        self.assertEqual(boost_sync["sync_interval"], 5)
        self.assertTrue(boost_sync["qr_boost_active"])

        # Thanh toán -> lệnh POWER_ON chờ ACK
        self.post_dryer_payment(amount=15000, external_id="dryer-sync-1")
        sync1 = self.client.get(reverse("dryer_sync_api", args=[self.dryer.dryer_id])).json()
        self.assertEqual(sync1["command"], "POWER_ON")
        self.assertTrue(sync1["is_powered"])
        self.assertEqual(sync1["sync_interval"], 10)
        cmd_id = sync1["command_id"]

        # Status API báo chưa esp32_confirmed trước khi ACK
        st_before = self.client.get(reverse("dryer_status_api", args=[self.dryer.dryer_id])).json()
        self.assertTrue(st_before["is_powered"])
        self.assertFalse(st_before["esp32_confirmed"])

        # Stale ACK không xóa lệnh
        stale = self.client.get(
            reverse("dryer_sync_api", args=[self.dryer.dryer_id]),
            {"ack": "wrong-ack-id"},
        ).json()
        self.assertEqual(stale["command"], "POWER_ON")

        # Đúng ACK -> xóa lệnh và status báo esp32_confirmed=True
        ack = self.client.get(
            reverse("dryer_sync_api", args=[self.dryer.dryer_id]),
            {"ack": cmd_id},
        ).json()
        self.assertEqual(ack["command"], "NONE")
        st_after = self.client.get(reverse("dryer_status_api", args=[self.dryer.dryer_id])).json()
        self.assertTrue(st_after["esp32_confirmed"])

    def test_dryer_admin_actions_and_qr_image_clamping(self):
        from unittest.mock import patch

        admin_obj = DryerAdmin(Dryer, AdminSite())
        req = RequestFactory().post("/admin/lottery/dryer/")
        req.session = self.client.session
        req._messages = FallbackStorage(req)
        qs = Dryer.objects.filter(pk=self.dryer.pk)

        admin_obj.power_on_test_5_mins(req, qs)
        self.dryer.refresh_from_db()
        self.assertEqual(self.dryer.pending_command, "POWER_ON")
        self.assertEqual(self.dryer.pending_duration, 5 * 60)
        self.assertTrue(self.dryer.is_powered)

        admin_obj.power_off_now(req, qs)
        self.dryer.refresh_from_db()
        self.assertEqual(self.dryer.pending_command, "POWER_OFF")
        self.assertFalse(self.dryer.is_powered)

        # Kiểm tra endpoint ảnh QR tự động kẹp về gói hợp lệ nếu truyền amount lạ
        fake_png = b"\x89PNG\r\n\x1a\n"
        with patch("lottery.views._fetch_vietqr_png_with_info", return_value=(fake_png, "image/png")) as mocked:
            qr_resp = self.client.get(
                reverse("dryer_qr_image_api", args=[self.dryer.dryer_id]),
                {"amount": "999", "download": "1"},
            )
            self.assertEqual(qr_resp.status_code, 200)
            self.assertEqual(qr_resp["Content-Type"], "image/png")
            self.assertIn("attachment", qr_resp["Content-Disposition"])
            self.assertIn("VietQR_DRYER01_15000.png", qr_resp["Content-Disposition"])
            call_args = mocked.call_args[0]
            self.assertEqual(call_args[4], "SAYDO DRYER01")
            self.assertEqual(call_args[5], 15000)
