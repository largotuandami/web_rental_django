from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from .models import DAILY_RENTAL_LIMIT_SECONDS, Bike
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
