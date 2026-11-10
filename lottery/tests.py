from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import DAILY_RENTAL_LIMIT_SECONDS, Bike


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

    def test_qr_amount_is_clamped_to_remaining_minutes(self):
        self.bike.add_rental_time(60 * 60)

        response = self.client.get(
            reverse("rent_bike", args=[self.bike.bike_id]),
            {"amount": 60000},
        )

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("amount=30000", body)
        self.assertNotIn("amount=60000", body)
