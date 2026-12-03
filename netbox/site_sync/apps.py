from django.apps import AppConfig
from django.conf import settings


class SiteSyncConfig(AppConfig):
    name = 'site_sync'

    def ready(self):
        if getattr(settings, 'SITE_SYNC_MODE', 'standalone') == 'slave':
            from .access import register_replica_guards
            register_replica_guards()
