from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from django.urls import reverse
import json

from .models import DAILY_RENTAL_LIMIT_SECONDS, Bike, PaymentLog
from .views import _available_qr_packages, rental_duration_for_amount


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
