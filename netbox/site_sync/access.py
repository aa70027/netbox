from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models.signals import m2m_changed, pre_delete, pre_save

from .models import ReplicaRecord

_importing = ContextVar('site_sync_importing', default=False)


@contextmanager
def importing_replica():
    token = _importing.set(True)
    try:
        yield
    finally:
        _importing.reset(token)


def protect_readonly_replica(sender, instance, using, raw=False, **kwargs):
    if (
        raw or _importing.get() or getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'slave'
    ):
        return
    if instance.pk is not None and ReplicaRecord.objects.using(using).filter(
        model=sender._meta.label_lower, local_id=instance.pk, editable=False,
    ).exists():
        raise PermissionDenied('This synchronized record is read-only on this Slave.')


def protect_readonly_scope(sender, instance, using, raw=False, **kwargs):
    if raw or _importing.get() or getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'slave':
        return
    from .reconcile import CABLE_ENDS, GENERIC_RELATIONS, MODELS, SHARED_CATALOG_MODELS, is_template_owner

    label = sender._meta.label_lower
    scope = [
        (model, getattr(instance, f'{field}_id'))
        for field, model in MODELS[label][1].items()
        if model not in SHARED_CATALOG_MODELS or is_template_owner(label, field)
    ]
    for attribute, _ in GENERIC_RELATIONS.get(label, {}).values():
        if target := getattr(instance, attribute):
            scope.append((target._meta.label_lower, target.pk))
    if label == 'dcim.cable':
        for end in CABLE_ENDS:
            scope.extend((target._meta.label_lower, target.pk) for target in getattr(instance, end))
    for model, pk in scope:
        if pk and ReplicaRecord.objects.using(using).filter(model=model, local_id=pk, editable=False).exists():
            raise PermissionDenied('The selected site scope is read-only on this Slave.')


def protect_membership(sender, instance, action, reverse, model, pk_set, using, **kwargs):
    if _importing.get() or action not in ('pre_add', 'pre_remove', 'pre_clear'):
        return
    protect_readonly_replica(type(instance), instance, using)
    from .reconcile import MODELS
    source_field, target_field = (f'{field}_id' for field in MODELS[sender._meta.label_lower][1])
    if reverse:
        source_field, target_field = target_field, source_field
    memberships = sender.objects.using(using).filter(**{source_field: instance.pk})
    if pk_set is not None:
        memberships = memberships.filter(**{f'{target_field}__in': pk_set})
    targets = pk_set if pk_set is not None else memberships.values(target_field)
    replicas = ReplicaRecord.objects.using(using).filter(editable=False)
    if (
        replicas.filter(model=model._meta.label_lower, local_id__in=targets).exists()
        or replicas.filter(model=sender._meta.label_lower, local_id__in=memberships.values('pk')).exists()
    ):
        raise PermissionDenied('This synchronized membership is read-only on this Slave.')


def protect_tag_assignment(sender, instance, action, using, **kwargs):
    if action in ('pre_add', 'pre_remove', 'pre_clear'):
        protect_readonly_replica(type(instance), instance, using)


def register_replica_guards():
    from .reconcile import MODELS
    for model in MODELS:
        pre_save.connect(protect_readonly_replica, sender=model, dispatch_uid=f'site-sync-save-{model}')
        pre_save.connect(protect_readonly_scope, sender=model, dispatch_uid=f'site-sync-scope-{model}')
        pre_delete.connect(protect_readonly_replica, sender=model, dispatch_uid=f'site-sync-delete-{model}')
    for model in (
        'dcim.interface_wireless_lans', 'dcim.interface_tagged_vlans', 'virtualization.vminterface_tagged_vlans',
        'ipam.vrf_import_targets', 'ipam.vrf_export_targets', 'ipam.service_ipaddresses', 'dcim.modulebay_module_bay_types',
        'dcim.modulebaytemplate_module_bay_types', 'dcim.moduletype_module_bay_types',
    ):
        m2m_changed.connect(protect_membership, sender=model, dispatch_uid=f'site-sync-membership-{model}')
    m2m_changed.connect(protect_tag_assignment, sender='extras.taggeditem', dispatch_uid='site-sync-tag-assignment')
