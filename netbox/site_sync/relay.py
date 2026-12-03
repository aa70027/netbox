import json
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.management.base import CommandError
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .config import slave_configuration
from .models import OutgoingState
from .pull import accept_pull, local_records, owned_identities, pull_request, pull_url, verify_pull_response
from .scheduling import scheduled_after, slave_state
from .transport import acknowledge, configuration, signed_batch
from .views import MAX_BATCH_BYTES, MAX_CHANGES


def check_relay(request):
    if (
        settings.SITE_SYNC_MODE != 'slave'
        or slave_configuration().transport not in ('browser', 'both')
    ):
        raise Http404
    if not request.user.is_superuser or not request.is_secure():
        raise PermissionDenied


@login_required
@require_POST
@never_cache
def prepare_relay(request):
    check_relay(request)
    try:
        source, recipient, token, urls = configuration()
    except CommandError:
        return JsonResponse({'error': 'relay_unconfigured'}, status=503)
    config = slave_configuration()
    state = slave_state(create=True, config=config)
    if not state.pending_id and not scheduled_after(
        timezone.localtime(), state.last_cycle or state.first_observed, config.schedule,
    ):
        return HttpResponse(status=204)
    message, body, headers = signed_batch(source, recipient, token)
    return JsonResponse({'message_id': message, 'urls': urls, 'body': body.decode(), 'headers': headers})


@login_required
@require_POST
@never_cache
def complete_relay(request):
    check_relay(request)
    try:
        source, recipient, token, _ = configuration()
        payload = json.loads(request.read(4096))
        message = UUID(payload['message_id'])
    except (CommandError, KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'invalid_relay_result'}, status=400)
    receipt = payload.get('receipt')
    if receipt:
        if not OutgoingState.objects.filter(recipient=recipient, pending_id=message).exists():
            return HttpResponse(status=204)
        if acknowledge(source, recipient, token, message, receipt):
            return HttpResponse(status=204)
        return JsonResponse({'error': 'invalid_receipt_signature'}, status=409)
    health = payload.get('health')
    error = payload.get('error')
    if (health, error) not in (('unreachable', 'network'), ('error', 'authentication'), ('error', 'upload')):
        return JsonResponse({'error': 'invalid_relay_result'}, status=400)
    OutgoingState.objects.filter(recipient=recipient, pending_id=message).update(health=health, error=error)
    return HttpResponse(status=204)


@login_required
@require_POST
@never_cache
def prepare_pull_relay(request):
    check_relay(request)
    if not slave_configuration().enable_pull:
        return HttpResponse(status=204)
    try:
        source, master, token, urls = configuration()
        raw = json.loads(request.read(1024))
        page = raw.get('page', 0)
        offset = raw.get('offset', 0)
        if type(page) is not int or not 0 <= page <= 100_000 or type(offset) is not int or not 0 <= offset < 2 * MAX_CHANGES:
            raise ValueError('Invalid page.')
    except (AttributeError, CommandError, ValueError):
        return JsonResponse({'error': 'invalid_pull_request'}, status=400)
    state = OutgoingState.objects.filter(recipient=master).first()
    if state is None or state.pending_id:
        return HttpResponse(status=204)
    owned = owned_identities(master, state.acknowledged)
    keys = owned[page * MAX_CHANGES:(page + 1) * MAX_CHANGES]
    versions = {key: state.acknowledged[key]['revision'] for key in keys}
    message, body, headers = pull_request(source, master, token, versions, page, offset)
    return JsonResponse({
        'message_id': message, 'urls': [pull_url(url) for url in urls], 'body': body.decode(), 'headers': headers,
        'local_more': len(owned) > (page + 1) * MAX_CHANGES,
    })


@login_required
@require_POST
@never_cache
def complete_pull_relay(request):
    check_relay(request)
    if not slave_configuration().enable_pull:
        raise Http404
    try:
        source, master, token, _ = configuration()
        raw = request.read(MAX_BATCH_BYTES * 2 + 4096)
        payload = json.loads(raw)
        data = json.loads(payload['body'])
        verify_pull_response(
            source, master, token, UUID(payload['message_id']), data, payload['headers'],
        )
    except (AttributeError, CommandError, KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'invalid_pull_receipt'}, status=400)
    state = OutgoingState.objects.filter(recipient=master).first()
    if state:
        accept_pull(source, master, data, local_records(source, state.acknowledged, master))
    return JsonResponse({'shared_more': bool(data.get('shared_more')), 'next_offset': data.get('next_offset')})
