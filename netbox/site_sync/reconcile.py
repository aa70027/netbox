from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.site_sync import RevisionDecision, evaluate_revision

from .models import ChangeOutcome, Peer, SyncedRecord

Status = ChangeOutcome.Status

# Explicitly map mutable operational fields. Cross-site relations use record UUIDs, never local PKs.
MODELS = {
    'dcim.site': (
        ('name', 'slug', 'status', 'description', 'facility', 'physical_address', 'shipping_address'),
        {},
    ),
    'dcim.rack': (('name', 'status', 'description', 'facility_id'), {'site': 'dcim.site'}),
}


def record_model(label):
    return apps.get_model(label)


def snapshot(record, fields, relations):
    values = {name: getattr(record, name) for name in fields}
    for field, label in relations.items():
        ref = SyncedRecord.objects.filter(model=label, local_id=getattr(record, f'{field}_id')).first()
        local_id = getattr(record, f'{field}_id')
        values[field] = str(ref.identity) if ref else {'unmapped_local_id': local_id}
    return values


def incoming_values(change, fields, relations):
    if not set(change.values) <= set(fields) | relations.keys():
        raise ValidationError('Unsupported fields.')
    values = {}
    for field, value in change.values.items():
        if field in relations:
            try:
                target = SyncedRecord.objects.get(identity=value, model=relations[field])
            except (SyncedRecord.DoesNotExist, ValidationError) as exc:
                raise ValidationError('Unresolved relationship.') from exc
            # A peer may reference only its own records unless it is allowed to edit other sites.
            if target.owner_id != change.receipt.peer_id and not (
                change.receipt.peer.two_way and change.receipt.peer.can_edit_other_sites
            ):
                raise ValidationError('Relationship outside site scope.')
            if not record_model(target.model).objects.filter(pk=target.local_id).exists():
                raise ValidationError('Referenced record no longer exists.')
            values[f'{field}_id'] = target.local_id
        elif isinstance(value, str):
            values[field] = value
        else:
            raise ValidationError('Expected a text value.')
    return values


@transaction.atomic
def apply_change(change, *, resolve=False):
    # Serialize attempts for one batch peer, and lock synced records when present.
    peer = Peer.objects.select_for_update().get(pk=change.receipt.peer_id)
    if not peer.enabled:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.REJECTED, 'reason': 'disabled_peer'},
        )[0]
    if change.model not in MODELS or change.deleted:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.PENDING, 'reason': 'unsupported_operation'},
        )[0]

    if not resolve:
        outcome = ChangeOutcome.objects.filter(change=change).first()
        if outcome and outcome.status != Status.PENDING:
            return outcome
    fields, relations = MODELS[change.model]
    model = record_model(change.model)
    mapping = SyncedRecord.objects.select_for_update().filter(identity=change.record_id).first()
    obj = None
    current_values = {}
    if mapping:
        if mapping.model != change.model or (
            mapping.owner_id != peer.pk and not (peer.two_way and peer.can_edit_other_sites)
        ):
            return ChangeOutcome.objects.update_or_create(
                change=change, defaults={'status': Status.REJECTED, 'reason': 'record_scope'},
            )[0]
        obj = model.objects.select_for_update().filter(pk=mapping.local_id).first()
        current_values = snapshot(obj, fields, relations) if obj else {}
    current = mapping.revision if mapping else None
    decision = evaluate_revision(current, change.base_revision, change.revision)
    if decision == RevisionDecision.ALREADY_APPLIED:
        return ChangeOutcome.objects.update_or_create(
            change=change, defaults={'status': Status.APPLIED, 'reason': ''},
        )[0]

    if not resolve and (decision == RevisionDecision.CONFLICT or (
        mapping and (obj is None or current_values != mapping.snapshot)
    )):
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.CONFLICT, 'reason': 'revision_conflict',
            'current_revision': current, 'current_values': current_values,
        })[0]

    try:
        with transaction.atomic():
            obj = obj or model()
            for field, value in incoming_values(change, fields, relations).items():
                setattr(obj, field, value)
            obj.full_clean()
            obj.save()
            if mapping is None:
                mapping = SyncedRecord(identity=change.record_id, owner=peer, model=change.model)
            mapping.local_id = obj.pk
            mapping.revision = change.revision
            mapping.snapshot = snapshot(obj, fields, relations)
            mapping.save()
    except (IntegrityError, ValidationError):
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.CONFLICT, 'reason': 'invalid_or_conflicting_record',
            'current_revision': current, 'current_values': current_values,
        })[0]

    return ChangeOutcome.objects.update_or_create(change=change, defaults={
        'status': Status.APPLIED, 'reason': '', 'resolved_at': timezone.now() if resolve else None,
    })[0]
