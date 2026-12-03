from django.db import models
from django.utils import timezone


class Peer(models.Model):
    """An explicitly registered data center."""

    identity = models.UUIDField(primary_key=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    encrypted_key = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField(default=True)
    two_way = models.BooleanField(default=False)
    share_inventory = models.BooleanField(default=False)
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


class SyncedRecord(models.Model):
    """Map a network-wide record ID to the primary key on this installation."""

    identity = models.UUIDField(primary_key=True)
    owner = models.ForeignKey(Peer, on_delete=models.PROTECT)
    model = models.CharField(max_length=64)
    local_id = models.PositiveBigIntegerField(null=True)
    revision = models.UUIDField()
    generation = models.PositiveBigIntegerField(default=1)
    snapshot = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('model', 'local_id'), name='site_sync_unique_local_record'),
        ]


class ChangeOutcome(models.Model):
    class Status(models.TextChoices):
        APPLIED = 'applied'
        CONFLICT = 'conflict'
        REJECTED = 'rejected'
        PENDING = 'pending'
        DISCARDED = 'discarded'

    change = models.OneToOneField(IncomingChange, on_delete=models.CASCADE, related_name='outcome')
    status = models.CharField(max_length=16, choices=Status, db_index=True)
    reason = models.CharField(max_length=64, blank=True)
    current_revision = models.UUIDField(null=True)
    current_values = models.JSONField(default=dict)
    resolved_at = models.DateTimeField(null=True)


class OutgoingState(models.Model):
    """Store exactly one pending batch and the last acknowledged revisions per destination."""

    recipient = models.UUIDField(primary_key=True)
    acknowledged = models.JSONField(default=dict)
    pending_id = models.UUIDField(null=True)
    pending = models.JSONField(default=list)
    last_success = models.DateTimeField(null=True)
    first_observed = models.DateTimeField(default=timezone.now)
    last_attempt = models.DateTimeField(null=True)
    last_cycle = models.DateTimeField(null=True)
    health = models.CharField(max_length=16, default='unknown')
    error = models.CharField(max_length=32, blank=True)
    cycle_sent = models.PositiveIntegerField(default=0)
    remaining = models.PositiveIntegerField(default=0)


class SlaveSettings(models.Model):
    """Non-secret settings for the local Slave, edited by an administrator."""

    identity = models.UUIDField()
    master_identity = models.UUIDField()
    master_urls = models.JSONField(default=list)
    transport = models.CharField(max_length=8, choices=(
        ('server', 'Server'), ('browser', 'Browser'), ('both', 'Both'),
    ))
    frequency = models.CharField(max_length=10, choices=(
        ('continuous', 'Continuous'), ('weekly', 'Weekly'), ('monthly', 'Monthly'),
    ))
    hour = models.PositiveSmallIntegerField(default=0)
    minute = models.PositiveSmallIntegerField(default=0)
    weekday = models.PositiveSmallIntegerField(default=0)
    day = models.PositiveSmallIntegerField(default=1)
    warning_amount = models.PositiveIntegerField(default=2)
    warning_unit = models.CharField(max_length=6, choices=(
        ('hours', 'Hours'), ('days', 'Days'), ('weeks', 'Weeks'), ('months', 'Months'),
    ))
    enable_pull = models.BooleanField(default=False)
    encrypted_key = models.TextField(blank=True, editable=False)


class ReplicaRecord(models.Model):
    """Network identity for an object imported from the Master into this Slave."""

    identity = models.UUIDField(primary_key=True)
    master = models.UUIDField(db_index=True)
    model = models.CharField(max_length=64)
    local_id = models.PositiveBigIntegerField(null=True)
    editable = models.BooleanField(default=False)
    generation = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('model', 'local_id'), name='site_sync_unique_imported_record'),
        ]
