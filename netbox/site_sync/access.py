from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models.signals import pre_delete, pre_save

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
    from .reconcile import CABLE_ENDS, GENERIC_RELATIONS, MODELS, SHARED_CATALOG_MODELS

    label = sender._meta.label_lower
    scope = [
        (model, getattr(instance, f'{field}_id'))
        for field, model in MODELS[label][1].items() if model not in SHARED_CATALOG_MODELS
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


def register_replica_guards():
    from .reconcile import MODELS
    for model in MODELS:
        pre_save.connect(protect_readonly_replica, sender=model, dispatch_uid=f'site-sync-save-{model}')
        pre_save.connect(protect_readonly_scope, sender=model, dispatch_uid=f'site-sync-scope-{model}')
        pre_delete.connect(protect_readonly_replica, sender=model, dispatch_uid=f'site-sync-delete-{model}')
