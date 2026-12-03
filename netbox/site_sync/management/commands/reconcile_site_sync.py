from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from site_sync.models import ChangeOutcome, IncomingChange, Peer
from site_sync.reconcile import apply_change


class Command(BaseCommand):
    help = 'Apply supported site synchronization changes or resolve a specific conflict.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=200)
        parser.add_argument('--revision', type=UUID)
        parser.add_argument('--choose', choices=('incoming', 'current'))

    def handle(self, *args, **options):
        if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'master':
            raise CommandError('Reconciliation is available in Master mode.')
        revision, choice = options['revision'], options['choose']
        if bool(revision) != bool(choice):
            raise CommandError('--revision and --choose must be provided together.')
        if revision:
            self.resolve(revision, choice)
            return
        if not 1 <= options['limit'] <= 1000:
            raise CommandError('--limit must be between 1 and 1000.')
        # Visit untouched entries before earlier pending entries so unsupported records do not block the inbox.
        base = IncomingChange.objects.select_related('receipt__peer').order_by('receipt__received', 'pk')
        untouched = list(base.filter(outcome__isnull=True)[:options['limit']])
        retry = base.filter(outcome__status=ChangeOutcome.Status.PENDING, outcome__reason='missing_dependency')
        pending = list(retry[:options['limit'] - len(untouched)])
        for change in [*untouched, *pending]:
            outcome = apply_change(change)
            self.stdout.write(f'{change.revision} {outcome.status} {outcome.reason}'.rstrip())

    @transaction.atomic
    def resolve(self, revision, choice):
        # Acquire the same peer-first lock order as automatic reconciliation.
        change = IncomingChange.objects.select_related('receipt__peer').filter(revision=revision).first()
        if change is None:
            raise CommandError('Unknown synchronization revision.')
        Peer.objects.select_for_update().get(pk=change.receipt.peer_id)
        outcome = ChangeOutcome.objects.select_for_update().filter(change=change).first()
        if outcome is None or outcome.status != ChangeOutcome.Status.CONFLICT:
            raise CommandError('This revision has no unresolved conflict.')
        if choice == 'current':
            outcome.status = ChangeOutcome.Status.DISCARDED
            outcome.resolved_at = timezone.now()
            outcome.save(update_fields=('status', 'resolved_at'))
        else:
            outcome = apply_change(outcome.change, resolve=True)
            if outcome.status != ChangeOutcome.Status.APPLIED:
                raise CommandError(f'Incoming change is still invalid: {outcome.reason}')
        self.stdout.write(f'{revision} {outcome.status}')
