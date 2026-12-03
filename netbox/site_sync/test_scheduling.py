from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings

from .models import OutgoingState
from .scheduling import public_status, scheduled_after, warning_periods


class CalendarScheduleTest(TestCase):
    def test_weekly_schedule_honors_hour_and_retries_unsent_cycle(self):
        schedule = {'frequency': 'weekly', 'weekday': 0, 'hour': 9, 'minute': 30}
        completed = datetime(2026, 1, 5, 10, tzinfo=UTC)
        before = datetime(2026, 1, 12, 9, 29, tzinfo=UTC)
        self.assertFalse(scheduled_after(before, completed, schedule))
        self.assertTrue(scheduled_after(before + timedelta(minutes=1), completed, schedule))

    def test_monthly_uses_last_day_when_configured_day_is_missing(self):
        schedule = {'frequency': 'monthly', 'day': 31, 'hour': 9, 'minute': 30}
        completed = datetime(2026, 1, 31, 10, tzinfo=UTC)
        before = datetime(2026, 2, 28, 9, 29, tzinfo=UTC)
        self.assertFalse(scheduled_after(before, completed, schedule))
        self.assertTrue(scheduled_after(before + timedelta(minutes=1), completed, schedule))

    def test_warning_uses_calendar_month_anniversary(self):
        start = datetime(2026, 1, 31, 9, tzinfo=UTC)
        interval = {'amount': 1, 'unit': 'months'}
        self.assertEqual(warning_periods(start, datetime(2026, 2, 28, 8, tzinfo=UTC), interval), 0)
        self.assertEqual(warning_periods(start, datetime(2026, 2, 28, 9, tzinfo=UTC), interval), 1)
        self.assertEqual(warning_periods(start, datetime(2026, 3, 31, 9, tzinfo=UTC), interval), 2)

    def test_failed_attempt_does_not_reset_warning_or_change_progress(self):
        master = uuid4()
        now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        OutgoingState.objects.create(
            recipient=master, last_success=now - timedelta(hours=5), last_attempt=now,
            health='error', error='authentication', cycle_sent=1, remaining=3,
        )
        with patch('site_sync.scheduling.timezone.now', return_value=now), override_settings(
            SITE_SYNC_MODE='slave', SITE_SYNC_MASTER_IDENTITY=master,
            SITE_SYNC_WARNING_INTERVAL={'amount': 2, 'unit': 'hours'},
        ):
            self.assertEqual(public_status(), {'health': 'error', 'error': 'authentication', 'periods': 2, 'percent': 25})
