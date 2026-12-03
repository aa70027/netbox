import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.utils.cache import patch_vary_headers
from django.views.decorators.http import require_http_methods

from core.site_sync import InvalidSyncEnvelope, SyncDirection, SyncEnvelope, receipt_signature

from .credentials import peer_key
from .custom_fields import WIRE_FIELD, validate_payload
from .models import IncomingChange, Peer, Receipt, ReceiveError
from .reconcile import CABLE_ENDS, GENERIC_RELATIONS, MODELS, deserialize_scalar

MAX_BATCH_BYTES = 512 * 1024
MAX_CHANGES = 200



def fail(code, status, sender=None):
    ReceiveError.objects.create(sender=sender, code=code)
    return JsonResponse({'error': 'invalid_authentication' if status == 403 else code}, status=status)


def parse_changes(body):
    payload = json.loads(body)
    if not isinstance(payload, dict) or set(payload) != {'changes'}:
        raise ValueError('Invalid payload')
    changes = payload['changes']
    if not isinstance(changes, list) or len(changes) > MAX_CHANGES:
        raise ValueError('Invalid change list')
    result = {}
    for entry in changes:
        if not isinstance(entry, dict) or set(entry) != {
            'record_id', 'revision', 'base_revision', 'model', 'deleted', 'values',
        }:
            raise ValueError('Invalid change')
        model = entry['model']
        if not isinstance(model, str) or model not in MODELS:
            raise ValueError('Unknown or excluded model')
        revision = UUID(entry['revision'])
        deleted = entry['deleted']
        values = entry['values']
        if revision in result or type(deleted) is not bool or not isinstance(values, dict) or (deleted and values):
            raise ValueError('Invalid revision or values')
        fields, relations = MODELS[model]
        extra = set(CABLE_ENDS) if model == 'dcim.cable' else GENERIC_RELATIONS.get(model, {}).keys()
        if set(values) - (set(fields) | relations.keys() | extra | {WIRE_FIELD}):
            raise ValueError('Unsupported change fields.')
        for field, value in values.items():
            if field == WIRE_FIELD:
                try:
                    validate_payload(value)
                except ValidationError as exc:
                    raise ValueError('Invalid synchronized custom fields.') from exc
            elif field in CABLE_ENDS:
                if not isinstance(value, list) or len(value) > 64:
                    raise ValueError('Invalid cable ends.')
                for reference in value:
                    UUID(reference)
            elif field in relations or field in extra:
                if value is not None:
                    UUID(value)
            elif field in ('units', 'vid_ranges', 'port_mappings'):
                try:
                    deserialize_scalar(None, field, value)
                except ValidationError as exc:
                    raise ValueError('Invalid synchronized inventory list.') from exc
            elif value is not None and type(value) not in (bool, int, str):
                raise ValueError('Invalid scalar value.')

        result[revision] = IncomingChange(
            record_id=UUID(entry['record_id']), revision=revision,
            base_revision=UUID(entry['base_revision']) if entry['base_revision'] is not None else None,
            model=model, deleted=deleted, values=values,
        )
    return result


@csrf_exempt
@require_http_methods(['POST', 'OPTIONS'])
def inbox(request):
    return relay_response(request, receive_batch)


def relay_response(request, handler):
    origin = request.headers.get('Origin')
    if origin and origin not in getattr(settings, 'SITE_SYNC_RELAY_ORIGINS', ()):
        return JsonResponse({'error': 'origin_not_allowed'}, status=403)
    if request.method == 'OPTIONS':
        if not origin or not request.is_secure() or getattr(settings, 'SITE_SYNC_MODE', '') != 'master':
            return HttpResponse(status=403)
        response = HttpResponse(status=204)
        response['Access-Control-Allow-Methods'] = 'POST'
        if request.headers.get('Access-Control-Request-Private-Network') == 'true':
            response['Access-Control-Allow-Private-Network'] = 'true'
        response['Access-Control-Allow-Headers'] = (
            'Content-Type, X-Sync-Sender, X-Sync-Recipient, X-Sync-Message, X-Sync-Time, X-Sync-Signature'
        )
    else:
        response = handler(request)
    response['Cache-Control'] = 'no-store'
    if origin:
        response['Access-Control-Allow-Origin'] = origin
        response['Access-Control-Expose-Headers'] = (
            'X-Sync-Sender, X-Sync-Recipient, X-Sync-Message, X-Sync-Time, X-Sync-Signature'
        )
        patch_vary_headers(response, ('Origin',))
    return response


def signed_receipt(receipt, token, recipient, status):
    return JsonResponse({
        'status': 'received', 'message_id': receipt.message_id, 'records': receipt.record_count,
        'proof': receipt_signature(
            token.encode(), recipient, receipt.peer_id, receipt.message_id, receipt.digest, receipt.record_count,
        ),
    }, status=status)


def receive_batch(request):
    """Accept signed batches into the inbox without mutating the operational database models."""
    if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'master':
        return JsonResponse({'error': 'disabled'}, status=404)
    if not request.is_secure():
        return JsonResponse({'error': 'https_required'}, status=400)
    try:
        recipient = UUID(str(settings.SITE_SYNC_IDENTITY))
    except ValueError:
        return JsonResponse({'error': 'master_identity_unconfigured'}, status=503)
    try:
        if int(request.META.get('CONTENT_LENGTH', 0)) > MAX_BATCH_BYTES:
            return fail('batch_too_large', 413)
        body = request.read(MAX_BATCH_BYTES + 1)
        if len(body) > MAX_BATCH_BYTES:
            return fail('batch_too_large', 413)
        message = SyncEnvelope(
            sender=UUID(request.headers['X-Sync-Sender']),
            recipient=UUID(request.headers['X-Sync-Recipient']),
            message_id=UUID(request.headers['X-Sync-Message']),
            direction=SyncDirection.PUSH,
            timestamp=int(request.headers['X-Sync-Time']),
            signature=request.headers['X-Sync-Signature'],
        )
    except RequestDataTooBig:
        return fail('batch_too_large', 413)
    except (KeyError, TypeError, ValueError):
        return fail('invalid_envelope', 400)

    with transaction.atomic():
        peer = Peer.objects.select_for_update().filter(identity=message.sender, enabled=True).first()
        if peer is None:
            return fail('unknown_peer', 403, message.sender)
        token = peer_key(peer.identity)
        if not token:
            return fail('missing_peer_key', 403, message.sender)
        try:
            message.verify(
                token.encode(), peer.identity, recipient, SyncDirection.PUSH,
                body, timezone.now(), timedelta(minutes=5),
            )
        except InvalidSyncEnvelope:
            return fail('invalid_authentication', 403, message.sender)
        digest = sha256(body).hexdigest()
        receipt = Receipt.objects.filter(peer=peer, message_id=message.message_id).first()
        if receipt:
            if receipt.digest != digest:
                return fail('message_id_conflict', 409, message.sender)
            return signed_receipt(receipt, token, recipient, 200)
        try:
            changes = parse_changes(body)
        except (AttributeError, TypeError, ValueError, RecursionError):
            return fail('invalid_payload', 400, message.sender)
        if IncomingChange.objects.filter(revision__in=changes).exists():
            return fail('duplicate_revision', 409, message.sender)
        try:
            with transaction.atomic():
                receipt = Receipt.objects.create(
                    peer=peer, message_id=message.message_id, digest=digest,
                    two_way=peer.two_way, record_count=len(changes),
                )
                for change in changes.values():
                    change.receipt = receipt
                IncomingChange.objects.bulk_create(changes.values())
        except IntegrityError:
            if IncomingChange.objects.filter(revision__in=changes).exists():
                return fail('duplicate_revision', 409, message.sender)
            raise
    return signed_receipt(receipt, token, recipient, 202)
