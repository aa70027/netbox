from calendar import monthrange
from datetime import UTC, timedelta
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from .config import slave_configuration
from .models import OutgoingState


def slave_state(*, create=False, config=None):
    config = config or slave_configuration()
    try:
        recipient = UUID(str(config.master_identity))
    except (AttributeError, ValueError):
        return None
    if create:
        return OutgoingState.objects.get_or_create(recipient=recipient)[0]
    return OutgoingState.objects.filter(recipient=recipient).first()


def previous_month(day):
    year, month = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return day.replace(year=year, month=month, day=min(day.day, monthrange(year, month)[1]))


def scheduled_after(now, completed, schedule):
    """Whether the current calendar slot has not yet been completed."""
    kind = schedule['frequency']
    if kind == 'continuous':
        return True
    hour, minute = schedule['hour'], schedule['minute']
    if kind == 'weekly':
        slot = now - timedelta(days=(now.weekday() - schedule['weekday']) % 7)
        slot = slot.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        if slot.timestamp() > now.timestamp():
            slot -= timedelta(weeks=1)
    elif kind == 'monthly':
        day = schedule['day']
        slot = now.replace(
            day=min(day, monthrange(now.year, now.month)[1]), hour=hour, minute=minute,
            second=0, microsecond=0, fold=0,
        )
        if slot.timestamp() > now.timestamp():
            previous = previous_month(now)
            slot = slot.replace(
                year=previous.year, month=previous.month, day=min(day, monthrange(previous.year, previous.month)[1]),
            )
    else:
        raise ValueError('Unknown site synchronization frequency.')
    return completed is None or completed.timestamp() < slot.timestamp()


def warning_periods(anchor, now, interval):
    amount, unit = interval['amount'], interval['unit']
    if unit == 'months':
        elapsed = (now.year - anchor.year) * 12 + now.month - anchor.month
        def deadline(period):
            year, month = divmod(anchor.year * 12 + anchor.month - 1 + amount * period, 12)
            return anchor.replace(year=year, month=month + 1, day=min(anchor.day, monthrange(year, month + 1)[1]))
        periods = max(0, elapsed // amount)
        return periods - 1 if periods and now < deadline(periods) else periods
    if unit not in ('hours', 'days', 'weeks'):
        raise ValueError('Unknown warning interval.')
    elapsed = now.astimezone(UTC) - anchor.astimezone(UTC)
    return max(0, elapsed // timedelta(**{unit: amount}))


def public_status():
    if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'slave':
        return None
    config = slave_configuration()
    state = slave_state(config=config)
    if state is None:
        return {'health': 'unknown', 'error': '', 'periods': 0, 'percent': 0}
    now = timezone.now()
    anchor = state.last_success or state.first_observed
    periods = warning_periods(
        timezone.localtime(anchor), timezone.localtime(now), config.warning_interval,
    )
    health = state.health
    if health == 'uploading' and (not state.last_attempt or now - state.last_attempt > timedelta(minutes=5)):
        health = 'unknown'
    if periods and health == 'complete':
        health = 'unknown'
    total = state.cycle_sent + state.remaining
    percent = state.cycle_sent * 100 // total if total else (100 if state.last_success else 0)
    return {'health': health, 'error': state.error, 'periods': periods, 'percent': percent}
