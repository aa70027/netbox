import hmac
import json
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from core.site_sync import SyncDirection, SyncEnvelope, receipt_signature

from .config import slave_configuration
from .credentials import master_key
from .models import OutgoingState
from .reconcile import CABLE_ENDS, INTERFACE_MODELS, MODELS, record_model, scalar
from .views import MAX_BATCH_BYTES, MAX_CHANGES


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
            if label == 'ipam.ipaddress':
                related = row.assigned_object
                if related and related._meta.label_lower not in INTERFACE_MODELS:
                    continue
                values['interface'] = str(wire_id(source, related._meta.label_lower, related.pk)) if related else None
            if label == 'ipam.vlan' and (row.group_id or row.qinq_svlan_id or row.qinq_role):
                continue
            if label in ('ipam.prefix', 'virtualization.cluster') and row.scope_id:
                continue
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
