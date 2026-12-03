from django.db import models


class Peer(models.Model):
    """An explicitly registered data center."""

    identity = models.UUIDField(primary_key=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    enabled = models.BooleanField(default=True)
    two_way = models.BooleanField(default=False)
    can_edit_other_sites = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class Receipt(models.Model):
    """A durable copy of an authenticated batch and its processing status."""

    peer = models.ForeignKey(Peer, on_delete=models.PROTECT)
    message_id = models.UUIDField()
    digest = models.CharField(max_length=64)
    two_way = models.BooleanField()
    record_count = models.PositiveIntegerField()
    received = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('peer', 'message_id'), name='site_sync_unique_receipt'),
        ]


class IncomingChange(models.Model):
    receipt = models.ForeignKey(Receipt, on_delete=models.CASCADE, related_name='changes')
    record_id = models.UUIDField(db_index=True)
    revision = models.UUIDField(unique=True)
    base_revision = models.UUIDField(null=True)
    model = models.CharField(max_length=64)
    deleted = models.BooleanField(default=False)
    values = models.JSONField(default=dict)


class ReceiveError(models.Model):
    sender = models.UUIDField(null=True, db_index=True)
    code = models.CharField(max_length=32)
    occurred = models.DateTimeField(auto_now_add=True, db_index=True)
