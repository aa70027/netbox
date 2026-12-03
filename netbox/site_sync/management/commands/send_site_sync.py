import json
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core.site_sync import SyncDirection, SyncEnvelope
from site_sync.models import OutgoingState
from site_sync.reconcile import CABLE_ENDS, MODELS, record_model, scalar
from site_sync.views import MAX_BATCH_BYTES, MAX_CHANGES


def wire_id(source, label, pk):
    return uuid5(source, f'{label}:{pk}')


def encode(changes):
    return json.dumps({'changes': changes}, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


@transaction.atomic
def prepare(source, recipient):
    state, _ = OutgoingState.objects.select_for_update().get_or_create(recipient=recipient)
    if state.pending_id:
        return state.pending_id, state.pending

    changes = []
    remaining = 0
    batch_full = False
    for label, (fields, relations) in MODELS.items():
        rows = record_model(label).objects.order_by('pk').iterator()
        for row in rows:
            identity = str(wire_id(source, label, row.pk))
            values = {field: scalar(row, field) for field in fields}
            if label == 'dcim.cable':
                ends = {end: list(getattr(row, end)) for end in CABLE_ENDS}
                if row.profile or any(
                    not items or any(item._meta.label_lower != 'dcim.interface' for item in items)
                    for items in ends.values()
                ):
                    continue
                values.update({
                    end: [str(wire_id(source, 'dcim.interface', item.pk)) for item in items]
                    for end, items in ends.items()
                })
            for field, linked_model in relations.items():
                local_id = getattr(row, f'{field}_id')
                values[field] = str(wire_id(source, linked_model, local_id)) if local_id else None
            digest = sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
            previous = state.acknowledged.get(identity)
            if previous and previous['digest'] == digest:
                continue
            remaining += 1
            if batch_full:
                continue
            change = {
                'record_id': identity, 'revision': str(uuid4()),
                'base_revision': previous['revision'] if previous else None,
                'model': label, 'deleted': False, 'values': values,
            }
            if len(changes) == MAX_CHANGES or len(encode([*changes, change])) > MAX_BATCH_BYTES:
                if not changes:
                    raise CommandError(f'Record {identity} exceeds the batch size limit.')
                batch_full = True
                continue
            changes.append(change)

    # An empty batch is an authenticated heartbeat for successful contact with Master.
    state.pending_id = uuid4()
    state.pending = changes
    state.remaining = remaining
    state.save(update_fields=('pending_id', 'pending', 'remaining'))
    return state.pending_id, changes


@transaction.atomic
def acknowledge(recipient, message_id):
    state = OutgoingState.objects.select_for_update().get(recipient=recipient)
    if state.pending_id != message_id:
        return
    for change in state.pending:
        state.acknowledged[change['record_id']] = {
            'revision': change['revision'],
            'digest': sha256(json.dumps(change['values'], sort_keys=True).encode()).hexdigest(),
        }
    state.cycle_sent += len(state.pending)
    state.remaining = max(0, state.remaining - len(state.pending))
    state.last_success = timezone.now()
    if not state.pending:
        state.last_cycle = state.last_success
        state.cycle_sent = 0
    state.health = 'uploading' if state.remaining else 'complete'
    state.error = ''
    state.pending_id = None
    state.pending = []
    state.save(update_fields=(
        'acknowledged', 'pending_id', 'pending', 'last_success', 'last_cycle',
        'cycle_sent', 'remaining', 'health', 'error',
    ))


class Command(BaseCommand):
    help = 'Send one authenticated inventory batch from Slave to a configured Master.'

    def handle(self, *args, **options):
        if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'slave':
            raise CommandError('Sending is available in Slave mode.')
        try:
            source = UUID(str(settings.SITE_SYNC_IDENTITY))
            recipient = UUID(str(settings.SITE_SYNC_MASTER_IDENTITY))
        except ValueError as exc:
            raise CommandError('Set valid Slave and Master identities.') from exc
        token = settings.SITE_SYNC_MASTER_KEY
        urls = settings.SITE_SYNC_MASTER_URLS
        if source == recipient or not token or not urls:
            raise CommandError('Set distinct identities, the Master key and at least one HTTPS inbox URL.')
        for url in urls:
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
                raise CommandError('Master inbox URLs must use HTTPS without embedded credentials.')

        message_id, changes = prepare(source, recipient)
        OutgoingState.objects.filter(recipient=recipient, pending_id=message_id).update(
            health='uploading', error='', last_attempt=timezone.now(),
        )
        body = encode(changes)
        envelope = SyncEnvelope.sign(
            token.encode(), source, recipient, message_id, SyncDirection.PUSH,
            int(timezone.now().timestamp()), body,
        )
        headers = {
            'Content-Type': 'application/json',
            'X-Sync-Sender': str(source),
            'X-Sync-Recipient': str(recipient),
            'X-Sync-Message': str(message_id),
            'X-Sync-Time': str(envelope.timestamp),
            'X-Sync-Signature': envelope.signature,
        }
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
                    if (
                        receipt.get('status') == 'received' and receipt.get('message_id') == str(message_id)
                        and receipt.get('records') == len(changes)
                    ):
                        acknowledge(recipient, message_id)
                        self.stdout.write(f'{len(changes)} changes accepted into the Master inbox.')
                        return
                failures.append(f'HTTP {response.status_code}')
            except (requests.RequestException, ValueError, AttributeError) as exc:
                failures.append(type(exc).__name__)
        OutgoingState.objects.filter(recipient=recipient, pending_id=message_id).update(
            health='error' if contacted else 'unreachable',
            error='authentication' if authentication_error else 'upload' if contacted else 'network',
        )
        raise CommandError(f'Master did not accept the batch ({", ".join(failures)}). Batch retained for retry.')
