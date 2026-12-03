from dataclasses import dataclass

from django.conf import settings

from .models import SlaveSettings


@dataclass(frozen=True)
class SlaveConfiguration:
    identity: object
    master_identity: object
    urls: tuple
    transport: str
    schedule: dict
    warning_interval: dict
    enable_pull: bool


def slave_configuration():
    row = SlaveSettings.objects.filter(pk=1).first()
    if row:
        return SlaveConfiguration(
            row.identity, row.master_identity, tuple(row.master_urls), row.transport,
            {key: getattr(row, key) for key in ('frequency', 'hour', 'minute', 'weekday', 'day')},
            {'amount': row.warning_amount, 'unit': row.warning_unit}, row.enable_pull,
        )
    return SlaveConfiguration(
        getattr(settings, 'SITE_SYNC_IDENTITY', None), getattr(settings, 'SITE_SYNC_MASTER_IDENTITY', None),
        tuple(getattr(settings, 'SITE_SYNC_MASTER_URLS', ())), getattr(settings, 'SITE_SYNC_TRANSPORT', 'server'),
        getattr(settings, 'SITE_SYNC_SCHEDULE', {'frequency': 'continuous'}),
        getattr(settings, 'SITE_SYNC_WARNING_INTERVAL', {'amount': 2, 'unit': 'days'}),
        getattr(settings, 'SITE_SYNC_ENABLE_PULL', False),
    )
