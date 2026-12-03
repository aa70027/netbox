from uuid import UUID, uuid4

from django.db import IntegrityError, transaction

from .models import Peer, SyncedRecord
from .reconcile import MODELS, record_model, snapshot


def register_master_inventory(master):
    """Register local records once, leaving existing ownership assignments intact."""
    owner, _ = Peer.objects.get_or_create(
        identity=UUID(str(master)), defaults={'name': 'Local Master', 'enabled': False},
    )
    for model, (fields, relations) in MODELS.items():
        records = record_model(model).objects.exclude(
            pk__in=SyncedRecord.objects.filter(model=model, local_id__isnull=False).values('local_id'),
        ).order_by('pk')
        for obj in records.iterator():
            current = snapshot(obj, fields, relations)
            try:
                with transaction.atomic():
                    SyncedRecord.objects.get_or_create(
                        model=model, local_id=obj.pk,
                        defaults={'identity': uuid4(), 'owner': owner, 'revision': uuid4(), 'snapshot': current},
                    )
            except IntegrityError:
                if not SyncedRecord.objects.filter(model=model, local_id=obj.pk).exists():
                    raise
