import hmac
import json
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from core.site_sync import SyncDirection, SyncEnvelope, receipt_signature

from .config import slave_configuration
from .credentials import master_key
from .models import OutgoingState, ReplicaRecord
from .reconcile import MODELS, record_model, serialize_inventory
from .views import MAX_BATCH_BYTES, MAX_CHANGES


def wire_id(source, label, pk, replicas=None):
    if replicas is not None and (label, pk) in replicas:
        return replicas[(label, pk)].identity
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
    existing_ids = set()
    replicas = {
        (record.model, record.local_id): record for record in ReplicaRecord.objects.filter(
            master=recipient, local_id__isnull=False,
        )
    }
    for label, (fields, relations) in MODELS.items():
        rows = record_model(label).objects.order_by('pk').iterator()
        for row in rows:
            identity = str(wire_id(source, label, row.pk, replicas))
            existing_ids.add(identity)
            if (replica := replicas.get((label, row.pk))) and not replica.editable:
                continue
            def reference(model, pk):
                return str(wire_id(source, model, pk, replicas)) if pk else None
            try:
                values = serialize_inventory(row, fields, relations, reference, label)
            except ValidationError:
                continue
            digest = sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
            previous = state.acknowledged.get(identity)
            if previous and previous['digest'] == digest and not previous.get('deleted'):
                previous.setdefault('model', label)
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

    for identity, previous in reversed(list(state.acknowledged.items())):
        label = previous.get('model')
        if identity in existing_ids or not label or previous.get('deleted') or label not in MODELS or previous.get('readonly'):
            continue
        remaining += 1
        if batch_full:
            continue
        change = {
            'record_id': identity, 'revision': str(uuid4()), 'base_revision': previous['revision'],
            'model': label, 'deleted': True, 'values': {},
        }
        if len(changes) == MAX_CHANGES or len(encode([*changes, change])) > MAX_BATCH_BYTES:
            batch_full = True
            continue
        changes.append(change)

    # An empty batch is an authenticated heartbeat for successful contact with Master.
    state.pending_id = uuid4()
    state.pending = changes
    state.remaining = remaining
    state.save(update_fields=('pending_id', 'pending', 'remaining', 'acknowledged'))
    return state.pending_id, changes


@transaction.atomic
def acknowledge(source, recipient, token, message_id, receipt):
    state = OutgoingState.objects.select_for_update().get(recipient=recipient)
    if state.pending_id != message_id:
        return False
    count = len(state.pending)
    proof = receipt_signature(
        token.encode(), recipient, source, message_id, sha256(encode(state.pending)).hexdigest(), count,
    )
    provided = receipt.get('proof') if isinstance(receipt, dict) else None
    if (
        not isinstance(provided, str) or not provided.isascii() or not hmac.compare_digest(proof, provided)
        or receipt.get('status') != 'received' or receipt.get('message_id') != str(message_id)
        or receipt.get('records') != count
    ):
        return False
    for change in state.pending:
        state.acknowledged[change['record_id']] = {
            'revision': change['revision'], 'model': change['model'], 'deleted': change['deleted'],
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
    return True


def is_master_url(url):
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme == 'https' and parsed.hostname and parsed.port != 0
            and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
            and parsed.path.endswith('/api/site-sync/inbox/')
        )
    except ValueError:
        return False


def configuration():
    config = slave_configuration()
    try:
        source = UUID(str(config.identity))
        recipient = UUID(str(config.master_identity))
    except ValueError as exc:
        raise CommandError('Set valid Slave and Master identities.') from exc
    token = master_key()
    urls = config.urls
    if source == recipient or not token or not urls:
        raise CommandError('Set distinct identities, the Master key and at least one HTTPS inbox URL.')
    if any(not is_master_url(url) for url in urls):
        raise CommandError('Master inbox URLs must use HTTPS and the synchronization inbox path.')

    return source, recipient, token, urls


def signed_batch(source, recipient, token):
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
    return message_id, body, headers
