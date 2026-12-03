from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from site_sync.models import ChangeOutcome, IncomingChange
from site_sync.reconcile import ConflictResolutionError, apply_change, resolve_conflict


class Command(BaseCommand):
    help = 'Apply supported site synchronization changes or resolve a specific conflict.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=200)
        parser.add_argument('--revision', type=UUID)
        parser.add_argument('--choose', choices=('incoming', 'current'))
        parser.add_argument('--review')

    def handle(self, *args, **options):
        if getattr(settings, 'SITE_SYNC_MODE', 'standalone') != 'master':
            raise CommandError('Reconciliation is available in Master mode.')
        revision, choice = options['revision'], options['choose']
        if bool(revision) != bool(choice):
            raise CommandError('--revision and --choose must be provided together.')
        if revision:
            self.resolve(revision, choice, options['review'])
            return
        if not 1 <= options['limit'] <= 1000:
            raise CommandError('--limit must be between 1 and 1000.')
        # Visit untouched entries before earlier pending entries so unsupported records do not block the inbox.
        base = IncomingChange.objects.select_related('receipt__peer').order_by('receipt__received', 'pk')
        untouched = list(base.filter(outcome__isnull=True)[:options['limit']])
        retry = base.filter(
            outcome__status=ChangeOutcome.Status.PENDING,
            outcome__reason__in=('missing_dependency', 'deferred_address', 'deferred_reference'),
        )
        pending = list(retry[:options['limit'] - len(untouched)])
        for change in [*untouched, *pending]:
            outcome = apply_change(change)
            self.stdout.write(f'{change.revision} {outcome.status} {outcome.reason}'.rstrip())

    def resolve(self, revision, choice, review=None):
        try:
            outcome = resolve_conflict(revision, choice, review)
        except ConflictResolutionError as exc:
            raise CommandError(str(exc)) from exc
        if outcome is None:
            raise CommandError('The current record changed. Review the conflict again.')
        if outcome.status == ChangeOutcome.Status.CONFLICT:
            raise CommandError(f'Incoming change is still invalid: {outcome.reason}')
        self.stdout.write(f'{revision} {outcome.status}')
