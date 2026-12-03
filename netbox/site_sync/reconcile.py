import json
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.site_sync import RevisionDecision, evaluate_revision

from .models import ChangeOutcome, IncomingChange, Peer, SyncedRecord

Status = ChangeOutcome.Status

# Explicitly map mutable operational fields. Cross-site relations use record UUIDs, never local PKs.
MODELS = {
    'dcim.manufacturer': (('name', 'slug', 'description'), {}),
    'dcim.devicerole': (('name', 'slug', 'description', 'color', 'vm_role'), {}),
    'dcim.platform': (
        ('name', 'slug', 'description'), {'manufacturer': 'dcim.manufacturer'},
    ),
    'dcim.devicetype': (
        ('model', 'slug', 'description', 'part_number', 'u_height', 'is_full_depth', 'exclude_from_utilization'),
        {'manufacturer': 'dcim.manufacturer', 'default_platform': 'dcim.platform'},
    ),
    'dcim.site': (
        ('name', 'slug', 'status', 'description', 'facility', 'physical_address', 'shipping_address'),
        {},
    ),
    'dcim.location': (
        ('name', 'slug', 'description', 'status'), {'site': 'dcim.site', 'parent': 'dcim.location'},
    ),
    'dcim.rack': (
        ('name', 'status', 'description', 'facility_id'), {'site': 'dcim.site', 'location': 'dcim.location'},
    ),
    'dcim.device': (
        ('name', 'serial', 'asset_tag', 'description', 'status', 'position', 'face'),
        {
            'site': 'dcim.site', 'location': 'dcim.location', 'rack': 'dcim.rack', 'role': 'dcim.devicerole',
            'device_type': 'dcim.devicetype', 'platform': 'dcim.platform',
        },
    ),
    'dcim.interface': (
        ('name', 'label', 'description', 'type', 'enabled', 'mgmt_only', 'speed', 'duplex', 'mtu', 'mark_connected'),
        {'device': 'dcim.device'},
    ),
    'dcim.cable': (('type', 'status', 'label', 'color', 'length', 'length_unit'), {}),
    'tenancy.tenantgroup': (
        ('name', 'slug', 'description'), {'parent': 'tenancy.tenantgroup'},
    ),
    'tenancy.tenant': (('name', 'slug', 'description'), {'group': 'tenancy.tenantgroup'}),
    'virtualization.clustertype': (('name', 'slug', 'description'), {}),
    'virtualization.clustergroup': (('name', 'slug', 'description'), {}),
    'virtualization.cluster': (
        ('name', 'status', 'description'),
        {
            'type': 'virtualization.clustertype', 'group': 'virtualization.clustergroup', 'tenant': 'tenancy.tenant',
        },
    ),
    'virtualization.virtualmachine': (
        ('name', 'status', 'description', 'serial', 'vcpus', 'memory', 'disk', 'start_on_boot'),
        {
            'site': 'dcim.site', 'cluster': 'virtualization.cluster', 'device': 'dcim.device',
            'platform': 'dcim.platform', 'role': 'dcim.devicerole', 'tenant': 'tenancy.tenant',
        },
    ),
    'virtualization.vminterface': (
        ('name', 'description', 'enabled', 'mtu'), {'virtual_machine': 'virtualization.virtualmachine'},
    ),
    'ipam.role': (('name', 'slug', 'description', 'weight'), {}),
    'ipam.vrf': (('name', 'rd', 'description', 'enforce_unique'), {}),
    'ipam.vlan': (
        ('vid', 'name', 'status', 'description'), {'site': 'dcim.site', 'role': 'ipam.role'},
    ),
    'ipam.prefix': (
        ('prefix', 'status', 'description', 'is_pool', 'mark_utilized'),
        {'vrf': 'ipam.vrf', 'vlan': 'ipam.vlan', 'role': 'ipam.role'},
    ),
    'ipam.iprange': (
        ('start_address', 'end_address', 'status', 'description', 'mark_populated', 'mark_utilized'),
        {'vrf': 'ipam.vrf', 'role': 'ipam.role'},
    ),
    'ipam.ipaddress': (
        ('address', 'status', 'role', 'dns_name', 'description'),
        {'vrf': 'ipam.vrf', 'nat_inside': 'ipam.ipaddress'},
    ),
}

CABLE_ENDS = ('a_terminations', 'b_terminations')
INTERFACE_MODELS = ('dcim.interface', 'virtualization.vminterface')


class MissingDependency(ValidationError):
    pass


def scalar(record, field):
    value = getattr(record, field)
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    if value is not None and type(value) not in (bool, int, str):
        return str(value)
    return value



def record_model(label):
    return apps.get_model(label)


def source_reference(label, local_id):
    if local_id is None:
        return None
    ref = SyncedRecord.objects.filter(model=label, local_id=local_id).first()
    return str(ref.identity) if ref else {'unmapped_local_id': local_id}


def snapshot(record, fields, relations):
    values = {name: scalar(record, name) for name in fields}
    for field, label in relations.items():
        values[field] = source_reference(label, getattr(record, f'{field}_id'))
    if record._meta.label_lower == 'dcim.cable':
        for end in CABLE_ENDS:
            values[end] = [
                source_reference(item._meta.label_lower, item.pk)
                for item in getattr(record, end)
            ]
    if record._meta.label_lower == 'ipam.ipaddress':
        related = record.assigned_object
        values['interface'] = source_reference(related._meta.label_lower, related.pk) if related else None
    return values


def resolve_reference(identity, label, peer):
    if not isinstance(identity, str):
        raise ValidationError('Expected a network-wide record ID.')
    try:
        identity = UUID(identity)
    except ValueError as exc:
        raise ValidationError('Invalid network-wide record ID.') from exc
    labels = (label,) if isinstance(label, str) else label
    target = SyncedRecord.objects.filter(identity=identity, model__in=labels).first()
    if not target:
        raise MissingDependency('Unresolved relationship.')
    if target.owner_id != peer.pk and not (peer.two_way and peer.can_edit_other_sites):
        raise ValidationError('Relationship outside site scope.')
    record = record_model(target.model).objects.select_for_update(of=('self',)).filter(pk=target.local_id).first()
    if not record:
        raise MissingDependency('Referenced record no longer exists.')
    return record


def incoming_values(change, fields, relations, model, peer):
    endpoints = CABLE_ENDS if change.model == 'dcim.cable' else ()
    generic = {'interface': ('assigned_object', INTERFACE_MODELS)} if change.model == 'ipam.ipaddress' else {}
    if not set(change.values) <= set(fields) | relations.keys() | set(endpoints) | generic.keys():
        raise ValidationError('Unsupported fields.')
    values = {}
    for field, value in change.values.items():
        if field in endpoints:
            if not isinstance(value, list) or not 1 <= len(value) <= 64:
                raise ValidationError('Expected a bounded list of interface IDs.')
            values[field] = [resolve_reference(identity, 'dcim.interface', peer) for identity in value]
        elif field in generic:
            attr, label = generic[field]
            values[attr] = resolve_reference(value, label, peer) if value else None
        elif field in relations:
            if value is None and model._meta.get_field(field).null:
                values[f'{field}_id'] = None
            else:
                values[f'{field}_id'] = resolve_reference(value, relations[field], peer).pk
        else:
            if value is not None and type(value) not in (str, bool, int):
                raise ValidationError('Expected a scalar value.')
            values[field] = model._meta.get_field(field).to_python(value)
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
        obj = model.objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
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
            for field, value in incoming_values(change, fields, relations, model, peer).items():
                setattr(obj, field, value)
            obj.full_clean()
            obj.save()
            if mapping is None:
                mapping = SyncedRecord(identity=change.record_id, owner=peer, model=change.model)
            mapping.local_id = obj.pk
            mapping.revision = change.revision
            mapping.snapshot = snapshot(obj, fields, relations)
            mapping.save()
    except MissingDependency:
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.PENDING, 'reason': 'missing_dependency',
        })[0]
    except (IntegrityError, ValidationError):
        return ChangeOutcome.objects.update_or_create(change=change, defaults={
            'status': Status.CONFLICT, 'reason': 'invalid_or_conflicting_record',
            'current_revision': current, 'current_values': current_values,
        })[0]

    return ChangeOutcome.objects.update_or_create(change=change, defaults={
        'status': Status.APPLIED, 'reason': '', 'resolved_at': timezone.now() if resolve else None,
    })[0]


class ConflictResolutionError(ValueError):
    pass


def review_digest(outcome):
    content = json.dumps([str(outcome.current_revision), outcome.current_values], sort_keys=True)
    return sha256(content.encode()).hexdigest()


@transaction.atomic
def resolve_conflict(revision, choice, review=None):
    change = IncomingChange.objects.select_related('receipt__peer').filter(revision=revision).first()
    if change is None:
        raise ConflictResolutionError('Unknown synchronization revision.')
    Peer.objects.select_for_update().get(pk=change.receipt.peer_id)
    outcome = ChangeOutcome.objects.select_for_update().filter(change=change).first()
    if outcome is None or outcome.status != ChangeOutcome.Status.CONFLICT:
        raise ConflictResolutionError('This revision has no unresolved conflict.')
    if review is not None and review != review_digest(outcome):
        return None
    if choice == 'current':
        outcome.status = ChangeOutcome.Status.DISCARDED
        outcome.resolved_at = timezone.now()
        outcome.save(update_fields=('status', 'resolved_at'))
        return outcome
    mapping = SyncedRecord.objects.select_for_update().filter(identity=change.record_id, model=change.model).first()
    current_revision = mapping.revision if mapping else None
    current_values = {}
    if mapping:
        obj = record_model(mapping.model).objects.select_for_update(of=('self',)).filter(pk=mapping.local_id).first()
        if obj:
            current_values = snapshot(obj, *MODELS[change.model])
    if current_revision != outcome.current_revision or current_values != outcome.current_values:
        outcome.current_revision = current_revision
        outcome.current_values = current_values
        outcome.reason = 'changed_since_review'
        outcome.save(update_fields=('current_revision', 'current_values', 'reason'))
        return None
    return apply_change(change, resolve=True)
