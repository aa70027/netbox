"""Signed retrieval of authorized Master inventory and edits."""

import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.site_sync import InvalidSyncEnvelope, SyncDirection, SyncEnvelope

from .access import importing_replica
from .credentials import peer_key
from .custom_fields import WIRE_FIELD, merge_values, validate_payload
from .exceptions import MissingDependency
from .models import ChangeOutcome, OutgoingState, Peer, ReplicaRecord, SyncedRecord
from .reconcile import (
    CABLE_ENDS, CABLE_TERMINALS, DEFERRED_ADDRESS_FIELDS, GENERIC_RELATIONS, MODELS, delete_record, deserialize_scalar, record_model,
    save_inventory_record, serialize_inventory, snapshot,
)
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
        payload = json.loads(body)
        page = payload.get('page', 0)
        if type(page) is not int or not 0 <= page <= 100_000:
            raise ValueError('Invalid page.')
        offset = payload.get('offset', 0)
        if type(offset) is not int or not 0 <= offset < 2 * MAX_CHANGES:
            raise ValueError('Invalid page offset.')
        versions = payload['revisions']
        if not isinstance(versions, dict) or len(versions) > MAX_CHANGES:
            raise ValueError('Invalid version list.')
        revisions = {UUID(key): UUID(value) for key, value in versions.items()}
    except InvalidSyncEnvelope:
        return fail('invalid_authentication', 403, envelope.sender)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return JsonResponse({'error': 'invalid_request'}, status=400)

    changes = []
    shared_more = False
    next_offset = None
    response_budget = MAX_BATCH_BYTES - 128
    remaining = response_budget
    with transaction.atomic():
        peer = Peer.objects.select_for_update().filter(identity=envelope.sender, enabled=True, two_way=True).first()
        if peer is not None:
            owned = SyncedRecord.objects.filter(owner=peer, pk__in=revisions).order_by('pk')
            shared = []
            if peer.share_inventory:
                order = Case(*[
                    When(model=label, then=Value(index)) for index, label in enumerate(MODELS)
                ], default=Value(len(MODELS)), output_field=IntegerField())
                start = page * MAX_CHANGES
                shared = list(SyncedRecord.objects.exclude(owner=peer).order_by(order, 'pk')[
                    start:start + MAX_CHANGES + 1
                ])
                shared_more = len(shared) > MAX_CHANGES
            selected = [*owned.values_list('pk', flat=True), *(row.pk for row in shared[:MAX_CHANGES])]
            fragment = selected[offset:]
            # Peers can request overlapping records in a different presentation order.
            locked = {
                mapping.pk: mapping for mapping in SyncedRecord.objects.select_for_update()
                .filter(pk__in=fragment).order_by('pk')
            }
            for position, identity in enumerate(fragment, start=offset):
                mapping = locked[identity]
                if mapping.model not in MODELS:
                    continue
                if ChangeOutcome.objects.filter(
                    Q(status=ChangeOutcome.Status.CONFLICT)
                    | Q(status=ChangeOutcome.Status.PENDING, reason__in=('deferred_address', 'deferred_reference')),
                    change__record_id=mapping.pk,
                ).exists():
                    continue
                obj = record_model(mapping.model).objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
                if not obj and mapping.local_id is not None:
                    mapping.local_id = None
                    mapping.revision = uuid4()
                    mapping.generation += 1
                    mapping.snapshot = {}
                    mapping.save(update_fields=('local_id', 'revision', 'generation', 'snapshot'))
                current = snapshot(obj, *MODELS[mapping.model]) if obj else {}
                if any(
                    isinstance(value, dict) or isinstance(value, list) and any(isinstance(item, dict) for item in value)
                    for field, value in current.items() if field != WIRE_FIELD
                ):
                    continue
                if WIRE_FIELD in current:
                    try:
                        validate_payload(current[WIRE_FIELD])
                    except ValidationError:
                        continue
                if obj and current != mapping.snapshot:
                    mapping.revision = uuid4()
                    mapping.generation += 1
                    mapping.snapshot = current
                    mapping.save(update_fields=('revision', 'generation', 'snapshot'))
                predecessor = revisions.get(mapping.pk)
                foreign = mapping.owner_id != peer.pk
                if not foreign and predecessor == mapping.revision:
                    continue
                change = {
                    'identity': str(mapping.pk), 'model': mapping.model, 'base_revision': str(predecessor) if predecessor else None,
                    'revision': str(mapping.revision), 'values': current, 'deleted': obj is None, 'shared': foreign,
                    'editable': peer.can_edit_other_sites if foreign else True, 'generation': mapping.generation,
                }
                change_size = len(canonical(change)) + 1
                if change_size > response_budget:
                    return fail('record_too_large', 413, envelope.sender)
                if change_size > remaining:
                    next_offset = position
                    break
                remaining -= change_size
                changes.append(change)
    result = {'changes': changes, 'shared_more': shared_more, 'next_offset': next_offset}
    response_body = canonical(result)
    signed = SyncEnvelope.sign(
        token.encode(), master, envelope.sender, envelope.message_id, SyncDirection.PULL,
        int(timezone.now().timestamp()), response_body,
    )
    headers = headers_for(signed)
    return HttpResponse(response_body, headers=headers)


def local_records(source, identities, master=None):
    records = {}
    mapped = {}
    if master is not None:
        mapped = {
            (row.model, row.local_id): row for row in ReplicaRecord.objects.filter(master=master)
            if row.local_id is not None
        }
    for model in MODELS:
        for pk in record_model(model).objects.order_by('pk').values_list('pk', flat=True).iterator():
            identity = str(wire_id(source, model, pk, mapped))
            if identity in identities:
                records[identity] = (model, pk)
    return records


def local_values(source, obj, fields, relations, master, label):
    def reference(model, pk):
        if pk is None:
            return None
        replica = ReplicaRecord.objects.filter(master=master, model=model, local_id=pk).first()
        return str(replica.identity if replica else wire_id(source, model, pk))
    return serialize_inventory(obj, fields, relations, reference, label)


def local_reference(local, identity, models):
    target = local.get(identity)
    if not target:
        raise MissingDependency('Missing Slave relation.')
    if target[0] not in models:
        raise ValidationError('Invalid Slave relation type.')
    obj = record_model(target[0]).objects.filter(pk=target[1]).first()
    if obj is None:
        raise MissingDependency('Missing Slave relation.')
    return obj


def assign_snapshot(obj, model, values, relations, local, *, defer_optional=False):
    deferred = False
    generic = GENERIC_RELATIONS.get(model, {})
    for field, value in values.items():
        if field == WIRE_FIELD:
            obj.custom_field_data, deferred = merge_values(
                obj, value, lambda identity, label: local_reference(local, identity, (label,)), MODELS,
                defer_optional=defer_optional,
            )
        elif field in relations:
            related = local_reference(local, value, (relations[field],)) if value is not None else None
            setattr(obj, f'{field}_id', related.pk if related else None)
        elif field in generic:
            attribute, models = generic[field]
            related = local_reference(local, value, models) if value else None
            setattr(obj, attribute, related)
        elif field in CABLE_ENDS and model == 'dcim.cable':
            setattr(obj, field, [local_reference(local, terminal, CABLE_TERMINALS) for terminal in value])
        else:
            setattr(obj, field, deserialize_scalar(type(obj), field, value))
    return deferred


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
        model = change['model']
        shared = change.get('shared', False)
        deleted = change.get('deleted', False)
        if model not in MODELS:
            continue
        current = state.acknowledged.get(identity)
        target = local.get(identity)
        replica = ReplicaRecord.objects.filter(identity=identity, master=master).first()
        if shared:
            if replica and replica.model != model:
                continue
            if replica and change['generation'] <= replica.generation:
                if change['generation'] == replica.generation and replica.editable != change['editable']:
                    replica.editable = change['editable']
                    replica.save(update_fields=('editable',))
                    if current:
                        current['readonly'] = not change['editable']
                        state.save(update_fields=('acknowledged',))
                continue
            if target and target[0] != model:
                continue
        elif not current or current['revision'] != change['base_revision'] or not target or target[0] != model:
            continue
        fields, relations = MODELS[model]
        extra = set(CABLE_ENDS) if model == 'dcim.cable' else GENERIC_RELATIONS.get(model, {}).keys()
        if not deleted and (set(change['values']) - {WIRE_FIELD}) != set(fields) | relations.keys() | extra:
            continue
        cls = record_model(model)
        obj = cls.objects.select_for_update(of=('self',)).filter(pk=target[1]).first() if target else None
        try:
            if obj and (not current or digest(local_values(source, obj, fields, relations, master, model)) != current['digest']):
                continue
        except ValidationError:
            continue
        if not obj and not shared:
            continue
        staged = False
        accepted_values = change['values']
        try:
            with transaction.atomic(), importing_replica():
                if deleted:
                    if obj:
                        delete_record(obj)
                    target = None
                else:
                    new = obj is None
                    obj = obj or cls()
                    deferred = DEFERRED_ADDRESS_FIELDS.get(model, ())
                    missing_addresses = {
                        field for field in deferred if accepted_values[field] and accepted_values[field] not in local
                    }
                    if shared and new and missing_addresses:
                        accepted_values = accepted_values | dict.fromkeys(missing_addresses)
                        staged = True
                    staged |= assign_snapshot(obj, model, accepted_values, relations, local, defer_optional=shared and new)
                    save_inventory_record(obj)
                    target = model, obj.pk
                    if staged:
                        accepted_values = local_values(source, obj, fields, relations, master, model)
                if shared:
                    ReplicaRecord.objects.update_or_create(identity=identity, master=master, defaults={
                        'model': model, 'local_id': target[1] if target else None,
                        'editable': change['editable'] and not staged, 'generation': 0 if staged else change['generation'],
                    })
        except (IntegrityError, ValidationError):
            continue
        if target:
            local[identity] = target
        else:
            local.pop(identity, None)
        state.acknowledged[identity] = {
            'revision': change['revision'], 'digest': digest(accepted_values), 'model': model, 'deleted': deleted,
            'readonly': shared and (staged or not change['editable']),
        }
        applied += 1
    if applied:
        state.save(update_fields=('acknowledged',))
    return applied


def pull_request(source, master, token, revisions, page=0, offset=0):
    body = canonical({'revisions': revisions, 'page': page, 'offset': offset})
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

def owned_identities(master, acknowledged):
    shared = {
        str(identity) for identity in ReplicaRecord.objects.filter(master=master).values_list('identity', flat=True)
    }
    return sorted(acknowledged.keys() - shared)


def fetch_updates(source, master, token, inbox_urls):
    state = OutgoingState.objects.get(recipient=master)
    identities = state.acknowledged
    local = local_records(source, identities, master)
    ids = owned_identities(master, identities)
    applied = 0
    page = offset = 0
    while True:
        start = page * MAX_CHANGES
        versions = {key: identities[key]['revision'] for key in ids[start:start + MAX_CHANGES]}
        message_id, body, headers = pull_request(source, master, token, versions, page, offset)
        data = None
        for inbox_url in inbox_urls:
            url = pull_url(inbox_url)
            try:
                reply = requests.post(url, data=body, headers=headers, timeout=(5, 15), allow_redirects=False)
                if reply.status_code != 200 or len(reply.content) > MAX_BATCH_BYTES:
                    continue
                candidate = reply.json()
                verify_pull_response(source, master, token, message_id, candidate, reply.headers)
                data = candidate
                applied += accept_pull(source, master, data, local)
                break
            except (KeyError, TypeError, ValueError, requests.RequestException):
                continue
        if data is None:
            break
        next_offset = data.get('next_offset')
        if type(next_offset) is int and offset < next_offset < 2 * MAX_CHANGES:
            offset = next_offset
            continue
        if not data.get('shared_more') and start + MAX_CHANGES >= len(ids):
            break
        page += 1
        offset = 0
    return applied
