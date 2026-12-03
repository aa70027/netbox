from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection, models
from django.test import RequestFactory, TransactionTestCase, override_settings

from .models import ChangeOutcome, IncomingChange, OutgoingState, Peer, Receipt
from .reconcile import apply_change, resolve_conflict, review_digest
from .views import inbox


class FixtureRack(models.Model):
    name = models.CharField(max_length=100)
    site = models.ForeignKey('FixtureSite', on_delete=models.PROTECT)
    location = models.ForeignKey('FixtureSite', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    status = models.CharField(max_length=50, default='active')
    description = models.CharField(max_length=200, blank=True)
    facility_id = models.CharField(max_length=50, blank=True)


class FixtureSite(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField()
    status = models.CharField(max_length=50, default='active')
    description = models.CharField(max_length=200, blank=True)
    facility = models.CharField(max_length=50, blank=True)
    physical_address = models.CharField(max_length=200, blank=True)
    shipping_address = models.CharField(max_length=200, blank=True)


@override_settings(SITE_SYNC_MODE='master')
class ReconciliationTest(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connection.schema_editor() as editor:
            editor.create_model(FixtureSite)
            editor.create_model(FixtureRack)

    @classmethod
    def tearDownClass(cls):
        with connection.schema_editor() as editor:
            editor.delete_model(FixtureRack)
            editor.delete_model(FixtureSite)
        super().tearDownClass()

    def setUp(self):
        self.sender = Peer.objects.create(identity=uuid4(), name='Sender')
        self.other = Peer.objects.create(identity=uuid4(), name='Other', two_way=True)
        self.record_id = uuid4()
        lookup = patch(
            'site_sync.reconcile.record_model',
            side_effect={'dcim.site': FixtureSite, 'dcim.rack': FixtureRack}.__getitem__,
        )
        lookup.start()
        self.addCleanup(lookup.stop)

    def change(self, peer, values, base=None, deleted=False):
        receipt = Receipt.objects.create(peer=peer, message_id=uuid4(), digest='0' * 64, record_count=1, two_way=False)
        return IncomingChange.objects.create(
            receipt=receipt, record_id=self.record_id, revision=uuid4(), base_revision=base,
            model='dcim.site', values=values, deleted=deleted,
        )

    def test_applies_valid_changes_and_retains_both_versions_of_a_conflict(self):
        original = self.change(self.sender, {'name': 'Office', 'slug': 'office'})
        self.assertEqual(apply_change(original).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(apply_change(original).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(FixtureSite.objects.count(), 1)

        record = FixtureSite.objects.get()
        record.description = 'Edited in Master'
        record.save()
        second = self.change(self.sender, {'description': 'Edited in Slave'}, original.revision)
        outcome = apply_change(second)
        self.assertEqual(outcome.status, ChangeOutcome.Status.CONFLICT)
        self.assertEqual(outcome.current_values['description'], 'Edited in Master')
        self.assertEqual(outcome.change.values['description'], 'Edited in Slave')
        record.refresh_from_db()
        self.assertEqual(record.description, 'Edited in Master')

        call_command('reconcile_site_sync', revision=second.revision, choose='incoming', stdout=StringIO())
        record.refresh_from_db()
        self.assertEqual(record.description, 'Edited in Slave')

    def test_resolution_requires_review_after_an_additional_local_change(self):
        first = self.change(self.sender, {'name': 'Office', 'slug': 'office'})
        apply_change(first)
        obj = FixtureSite.objects.get()
        obj.description = 'Local version one'
        obj.save()
        incoming = self.change(self.sender, {'description': 'Remote'}, first.revision)
        previously_reviewed = review_digest(apply_change(incoming))
        obj.description = 'Local version two'
        obj.save()

        self.assertIsNone(resolve_conflict(incoming.revision, 'incoming', previously_reviewed))
        outcome = ChangeOutcome.objects.get(change=incoming)
        self.assertEqual(outcome.current_values['description'], 'Local version two')
        self.assertIsNone(resolve_conflict(incoming.revision, 'incoming', previously_reviewed))
        self.assertEqual(
            resolve_conflict(incoming.revision, 'incoming', review_digest(outcome)).status,
            ChangeOutcome.Status.APPLIED,
        )

    def test_cross_site_edit_requires_both_permissions_and_delete_is_staged(self):
        original = self.change(self.sender, {'name': 'Office', 'slug': 'office'})
        self.assertEqual(apply_change(original).status, ChangeOutcome.Status.APPLIED)
        denied = self.change(self.other, {'description': 'Forbidden'}, original.revision)
        self.assertEqual(apply_change(denied).status, ChangeOutcome.Status.REJECTED)

        self.other.can_edit_other_sites = True
        self.other.save()
        allowed = self.change(self.other, {'description': 'Allowed'}, original.revision)
        self.assertEqual(apply_change(allowed).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(FixtureSite.objects.get().description, 'Allowed')
        delete = self.change(self.sender, {}, allowed.revision, deleted=True)
        self.assertEqual(apply_change(delete).status, ChangeOutcome.Status.PENDING)
        self.assertTrue(FixtureSite.objects.exists())


    def test_rack_is_retried_after_its_site_arrives_and_resolves_local_foreign_key(self):
        rack = self.change(self.sender, {'name': 'Rack 1', 'site': str(self.record_id), 'location': None})
        rack.model = 'dcim.rack'
        rack.record_id = uuid4()
        rack.save()
        waiting = apply_change(rack)
        self.assertEqual(waiting.status, ChangeOutcome.Status.PENDING)
        self.assertEqual(waiting.reason, 'missing_dependency')
        self.assertFalse(FixtureRack.objects.exists())

        site = self.change(self.sender, {'name': 'Datacenter', 'slug': 'datacenter'})
        call_command('reconcile_site_sync', stdout=StringIO())
        self.assertEqual(ChangeOutcome.objects.get(change=site).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(ChangeOutcome.objects.get(change=rack).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(FixtureRack.objects.get().site_id, FixtureSite.objects.get().pk)

    def test_sender_retries_until_master_acknowledges_and_sends_only_changes(self):
        master = uuid4()
        secret = 'test-only-signing-secret'
        output = StringIO()
        FixtureSite.objects.create(name='Local Office', slug='local-office')

        class Reply:
            def __init__(self, response):
                self.status_code = response.status_code
                self.content = response.content

            def json(self):
                import json
                return json.loads(self.content)

        def remote(url, *, data, headers, timeout, allow_redirects):
            request = RequestFactory().post('/api/site-sync/inbox/', data, content_type='application/json', headers=headers, secure=True)
            with override_settings(
                SITE_SYNC_MODE='master', SITE_SYNC_IDENTITY=master,
                SITE_SYNC_PEER_KEYS={str(self.sender.pk): secret},
            ):
                return Reply(inbox(request))

        with override_settings(
            SITE_SYNC_MODE='slave', SITE_SYNC_IDENTITY=self.sender.pk, SITE_SYNC_MASTER_IDENTITY=master,
            SITE_SYNC_MASTER_KEY=secret, SITE_SYNC_MASTER_URLS=('https://master.example/api/site-sync/inbox/',),
        ), patch(
            'site_sync.management.commands.send_site_sync.MODELS',
            {'dcim.site': (('name', 'slug'), {})},
        ), patch(
            'site_sync.management.commands.send_site_sync.record_model', return_value=FixtureSite,
        ), patch('site_sync.management.commands.send_site_sync.requests.post') as post:
            from django.core.management.base import CommandError
            from requests.exceptions import Timeout
            post.side_effect = Timeout()
            with self.assertRaises(CommandError):
                call_command('send_site_sync', stdout=output)
            pending_id = OutgoingState.objects.get().pending_id
            post.side_effect = remote
            call_command('send_site_sync', stdout=output)
            call_command('send_site_sync', stdout=output)
        self.assertEqual(Receipt.objects.get(record_count=1).message_id, pending_id)
        self.assertEqual(Receipt.objects.filter(record_count=0).count(), 1)
        self.assertEqual(IncomingChange.objects.count(), 1)
        self.assertIsNone(OutgoingState.objects.get().pending_id)
