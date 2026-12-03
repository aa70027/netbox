import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.site_sync import InvalidSyncEnvelope, SyncDirection, SyncEnvelope

from .models import IncomingChange, Peer, Receipt, ReceiveError

MAX_BATCH_BYTES = 512 * 1024
MAX_CHANGES = 200
SUPPORTED_MODELS = frozenset({
    'dcim.site', 'dcim.region', 'dcim.sitegroup', 'dcim.location', 'dcim.rack',
    'dcim.racktype', 'dcim.rackrole', 'dcim.device', 'dcim.devicetype', 'dcim.devicerole',
    'dcim.manufacturer', 'dcim.platform', 'dcim.interface', 'dcim.cable', 'dcim.cabletermination',
    'dcim.frontport', 'dcim.rearport', 'dcim.consoleport', 'dcim.consoleserverport',
    'dcim.powerport', 'dcim.poweroutlet', 'ipam.ipaddress', 'ipam.prefix', 'ipam.iprange',
    'ipam.vrf', 'ipam.vlan', 'ipam.vlangroup', 'ipam.role', 'tenancy.tenant', 'tenancy.tenantgroup',
    'virtualization.virtualmachine', 'virtualization.cluster', 'virtualization.clustertype',
    'virtualization.clustergroup', 'virtualization.vminterface',
})


def fail(code, status, sender=None):
    ReceiveError.objects.create(sender=sender, code=code)
    return JsonResponse({'error': code}, status=status)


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
        if not isinstance(model, str) or model not in SUPPORTED_MODELS:
            raise ValueError('Unknown or excluded model')
        revision = UUID(entry['revision'])
        deleted = entry['deleted']
        values = entry['values']
        if revision in result or type(deleted) is not bool or not isinstance(values, dict) or (deleted and values):
            raise ValueError('Invalid revision or values')
        result[revision] = IncomingChange(
            record_id=UUID(entry['record_id']), revision=revision,
            base_revision=UUID(entry['base_revision']) if entry['base_revision'] is not None else None,
            model=model, deleted=deleted, values=values,
        )
    return result


@csrf_exempt
@require_POST
def inbox(request):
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
        token = settings.SITE_SYNC_PEER_KEYS.get(str(peer.identity))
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
            return JsonResponse({'status': 'received', 'message_id': message.message_id, 'records': receipt.record_count})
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
    return JsonResponse({'status': 'received', 'message_id': message.message_id, 'records': len(changes)}, status=202)
