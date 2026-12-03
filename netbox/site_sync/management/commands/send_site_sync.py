import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from site_sync.config import slave_configuration
from site_sync.models import OutgoingState
from site_sync.pull import fetch_updates
from site_sync.transport import acknowledge, configuration, signed_batch


class Command(BaseCommand):
    help = 'Send one authenticated inventory batch from Slave to a configured Master.'

    def handle(self, *args, **options):
        if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'slave':
            raise CommandError('Sending is available in Slave mode.')
        source, recipient, token, urls = configuration()
        message_id, body, headers = signed_batch(source, recipient, token)
        failures = []
        contacted = False
        authentication_error = False
        for url in urls:
            try:
                response = requests.post(url, data=body, headers=headers, timeout=(5, 15), allow_redirects=False)
                contacted = True
                authentication_error |= response.status_code in (401, 403)
                if response.status_code in (200, 202):
                    receipt = response.json()
                    if acknowledge(source, recipient, token, message_id, receipt):
                        self.stdout.write(f"Master accepted {receipt['records']} changes into its inbox.")
                        if slave_configuration().enable_pull:
                            applied = fetch_updates(source, recipient, token, urls)
                            self.stdout.write(f'{applied} Master changes applied locally.')
                        return
                failures.append(f'HTTP {response.status_code}')
            except (requests.RequestException, ValueError, AttributeError) as exc:
                failures.append(type(exc).__name__)
        OutgoingState.objects.filter(recipient=recipient, pending_id=message_id).update(
            health='error' if contacted else 'unreachable',
            error='authentication' if authentication_error else 'upload' if contacted else 'network',
        )
        raise CommandError(f'Master did not accept the batch ({", ".join(failures)}). Batch retained for retry.')
