"""Signed pull of Master edits to records already owned by a two-way Slave."""

import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.site_sync import InvalidSyncEnvelope, SyncDirection, SyncEnvelope

from .credentials import peer_key
from .models import ChangeOutcome, OutgoingState, Peer, SyncedRecord
from .reconcile import MODELS, record_model, snapshot
from .transport import wire_id
from .views import MAX_BATCH_BYTES, MAX_CHANGES, fail, relay_response


def canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def headers_for(message):
    return {
        'Content-Type': 'application/json',
        'X-Sync-Sender': str(message.sender), 'X-Sync-Recipient': str(message.recipient),
        'X-Sync-Message': str(message.message_id), 'X-Sync-Time': str(message.timestamp),
        'X-Sync-Signature': message.signature,
    }


def read_envelope(headers):
    return SyncEnvelope(
        UUID(headers['X-Sync-Sender']), UUID(headers['X-Sync-Recipient']), UUID(headers['X-Sync-Message']),
        SyncDirection.PULL, int(headers['X-Sync-Time']), headers['X-Sync-Signature'],
    )


@csrf_exempt
@require_http_methods(['POST', 'OPTIONS'])
def pull(request):
    return relay_response(request, receive_pull)


def receive_pull(request):
    if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'master':
        return JsonResponse({'error': 'disabled'}, status=404)
    if not request.is_secure():
        return JsonResponse({'error': 'https_required'}, status=400)
    try:
        body = request.read(MAX_BATCH_BYTES + 1)
        if len(body) > MAX_BATCH_BYTES:
            return JsonResponse({'error': 'batch_too_large'}, status=413)
        envelope = read_envelope(request.headers)
        master = UUID(str(settings.SITE_SYNC_IDENTITY))
        if not Peer.objects.filter(identity=envelope.sender, enabled=True, two_way=True).exists():
            return fail('pull_not_allowed', 403, envelope.sender)
        token = peer_key(envelope.sender)
        if not token:
            return fail('invalid_authentication', 403, envelope.sender)
        envelope.verify(
            token.encode(), envelope.sender, master, SyncDirection.PULL, body, timezone.now(), timedelta(minutes=5),
        )
        versions = json.loads(body)['revisions']
        if not isinstance(versions, dict) or len(versions) > MAX_CHANGES:
            raise ValueError('Invalid version list.')
        revisions = {UUID(key): UUID(value) for key, value in versions.items()}
    except InvalidSyncEnvelope:
        return fail('invalid_authentication', 403, envelope.sender)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return JsonResponse({'error': 'invalid_request'}, status=400)

    changes = []
    with transaction.atomic():
        peer = Peer.objects.select_for_update().filter(identity=envelope.sender, enabled=True, two_way=True).first()
        if peer is not None:
            for mapping in SyncedRecord.objects.select_for_update().filter(owner=peer, pk__in=revisions).order_by('pk'):
                if mapping.model not in MODELS:
                    continue
                obj = record_model(mapping.model).objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
                if not obj or ChangeOutcome.objects.filter(
                    change__record_id=mapping.pk, status=ChangeOutcome.Status.CONFLICT,
                ).exists():
                    continue
                current = snapshot(obj, *MODELS[mapping.model])
                # Generic relationships and cable ends need their own merge rules.
                if mapping.model in ('dcim.cable', 'ipam.ipaddress'):
                    continue
                # A Master-local relation without a network identity is not exportable.
                if any(isinstance(value, (dict, list)) for value in current.values()):
                    continue
                if current != mapping.snapshot:
                    mapping.revision = uuid4()
                    mapping.snapshot = current
                    mapping.save(update_fields=('revision', 'snapshot'))
                predecessor = revisions[mapping.pk]
                if predecessor != mapping.revision:
                    change = {
                        'identity': str(mapping.pk), 'model': mapping.model, 'base_revision': str(predecessor),
                        'revision': str(mapping.revision), 'values': current,
                    }
                    if len(canonical({'changes': [*changes, change]})) > MAX_BATCH_BYTES:
                        break
                    changes.append(change)
    result = {'changes': changes}
    signed = SyncEnvelope.sign(
        token.encode(), master, envelope.sender, envelope.message_id, SyncDirection.PULL,
        int(timezone.now().timestamp()), canonical(result),
    )
    headers = headers_for(signed)
    headers.pop('Content-Type')
    return JsonResponse(result, headers=headers)


def local_records(source, identities):
    records = {}
    for model, (fields, relations) in MODELS.items():
        if model in ('dcim.cable', 'ipam.ipaddress'):
            continue
        for obj in record_model(model).objects.order_by('pk').iterator():
            identity = str(wire_id(source, model, obj.pk))
            if identity in identities:
                records[identity] = (model, obj.pk)
    return records


def local_values(source, obj, fields, relations):
    from .reconcile import scalar

    result = {field: scalar(obj, field) for field in fields}
    for field, label in relations.items():
        pk = getattr(obj, f'{field}_id')
        result[field] = str(wire_id(source, label, pk)) if pk else None
    return result


def digest(values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@transaction.atomic
def accept_pull(source, master, data, local):
    state = OutgoingState.objects.select_for_update().get(recipient=master)
    if state.pending_id:
        return 0
    applied = 0
    for change in data.get('changes', ()):
        identity = change['identity']
        current = state.acknowledged.get(identity)
        target = local.get(identity)
        if not current or not target or current['revision'] != change['base_revision'] or target[0] != change['model']:
            continue
        fields, relations = MODELS[target[0]]
        if set(change['values']) != set(fields) | relations.keys():
            continue
        obj = record_model(target[0]).objects.select_for_update(of=('self',)).filter(pk=target[1]).first()
        if not obj or digest(local_values(source, obj, fields, relations)) != current['digest']:
            # Keep the Slave version intact. Its normal push will surface any conflict on Master.
            continue
        try:
            with transaction.atomic():
                for field, value in change['values'].items():
                    if field in relations:
                        related = local.get(value)
                        if value is not None and (not related or related[0] != relations[field]):
                            raise ValidationError('Missing Slave relation.')
                        setattr(obj, f'{field}_id', related[1] if related else None)
                    else:
                        setattr(obj, field, obj._meta.get_field(field).to_python(value))
                obj.full_clean()
                obj.save()
        except (IntegrityError, ValidationError):
            continue
        state.acknowledged[identity] = {'revision': change['revision'], 'digest': digest(change['values'])}
        applied += 1
    if applied:
        state.save(update_fields=('acknowledged',))
    return applied



def pull_request(source, master, token, revisions):
    body = canonical({'revisions': revisions})
    message = SyncEnvelope.sign(
        token.encode(), source, master, uuid4(), SyncDirection.PULL, int(timezone.now().timestamp()), body,
    )
    return message.message_id, body, headers_for(message)


def pull_url(inbox_url):
    return inbox_url.rsplit('/', 2)[0] + '/pull/'


def verify_pull_response(source, master, token, message_id, data, headers):
    envelope = read_envelope(headers)
    if envelope.message_id != message_id:
        raise InvalidSyncEnvelope('Unexpected pull response.')
    envelope.verify(
        token.encode(), master, source, SyncDirection.PULL, canonical(data), timezone.now(), timedelta(minutes=5),
    )

def fetch_updates(source, master, token, inbox_urls):
    state = OutgoingState.objects.get(recipient=master)
    identities = state.acknowledged
    if not identities:
        return 0
    local = local_records(source, identities)
    ids = list(local)
    applied = 0
    for start in range(0, len(ids), MAX_CHANGES):
        versions = {key: identities[key]['revision'] for key in ids[start:start + MAX_CHANGES]}
        message_id, body, headers = pull_request(source, master, token, versions)
        for inbox_url in inbox_urls:
            url = pull_url(inbox_url)
            try:
                reply = requests.post(url, data=body, headers=headers, timeout=(5, 15), allow_redirects=False)
                if reply.status_code != 200 or len(reply.content) > MAX_BATCH_BYTES:
                    continue
                data = reply.json()
                verify_pull_response(source, master, token, message_id, data, reply.headers)
                applied += accept_pull(source, master, data, local)
                break
            except (KeyError, TypeError, ValueError, requests.RequestException):
                continue
    return applied
