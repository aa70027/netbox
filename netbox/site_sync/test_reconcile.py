import json
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection, models
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone

from core.site_sync import SyncDirection, SyncEnvelope

from .models import ChangeOutcome, IncomingChange, OutgoingState, Peer, Receipt, SyncedRecord
from .pull import accept_pull, canonical, digest, headers_for, pull, pull_request, verify_pull_response
from .reconcile import apply_change, resolve_conflict, review_digest
from .views import inbox


class FixtureRack(models.Model):
    name = models.CharField(max_length=100)
    site = models.ForeignKey('FixtureSite', on_delete=models.PROTECT)
    location = models.ForeignKey('FixtureSite', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    status = models.CharField(max_length=50, default='active')
    description = models.CharField(max_length=200, blank=True)
    facility_id = models.CharField(max_length=50, blank=True)

    rack_type_id = group_id = role_id = tenant_id = None
    serial = asset_tag = form_factor = None
    width = u_height = starting_unit = desc_units = None
    outer_width = outer_height = outer_depth = outer_unit = mounting_depth = None
    weight = max_weight = weight_unit = None


class FixtureSite(models.Model):
    region = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    group = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    tenant = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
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

    def test_keep_current_requires_review_of_latest_version_from_another_slave(self):
        self.sender.two_way = self.sender.can_edit_other_sites = True
        self.sender.save()
        self.other.can_edit_other_sites = True
        self.other.save()
        original = self.change(self.sender, {'name': 'Office', 'slug': 'office'})
        apply_change(original)
        winner = self.change(self.other, {'description': 'Other Slave edit'}, original.revision)
        competing = self.change(self.sender, {'description': 'Owning Slave edit'}, original.revision)
        apply_change(winner)
        conflict = apply_change(competing)
        previous_review = review_digest(conflict)
        followup = self.change(self.other, {'description': 'Newer edit'}, winner.revision)
        apply_change(followup)

        self.assertIsNone(resolve_conflict(competing.revision, 'current', previous_review))
        conflict.refresh_from_db()
        self.assertEqual(conflict.status, ChangeOutcome.Status.CONFLICT)
        self.assertEqual(conflict.current_values['description'], 'Newer edit')
        self.assertEqual(conflict.change.values['description'], 'Owning Slave edit')
        resolved = resolve_conflict(competing.revision, 'current', review_digest(conflict))
        self.assertEqual(resolved.status, ChangeOutcome.Status.DISCARDED)
        self.assertEqual(FixtureSite.objects.get().description, 'Newer edit')

    def test_cross_site_edit_requires_both_permissions_and_delete_preserves_dependencies(self):
        original = self.change(self.sender, {'name': 'Office', 'slug': 'office'})
        self.assertEqual(apply_change(original).status, ChangeOutcome.Status.APPLIED)
        denied = self.change(self.other, {'description': 'Forbidden'}, original.revision)
        self.assertEqual(apply_change(denied).status, ChangeOutcome.Status.REJECTED)

        self.other.can_edit_other_sites = True
        self.other.save()
        allowed = self.change(self.other, {'description': 'Allowed'}, original.revision)
        self.assertEqual(apply_change(allowed).status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(FixtureSite.objects.get().description, 'Allowed')
        rack = FixtureRack.objects.create(name='Dependent Rack', site=FixtureSite.objects.get())
        delete = self.change(self.sender, {}, allowed.revision, deleted=True)
        self.assertEqual(apply_change(delete).status, ChangeOutcome.Status.PENDING)
        self.assertTrue(FixtureSite.objects.exists())
        rack.delete()
        self.assertEqual(apply_change(delete).status, ChangeOutcome.Status.APPLIED)
        self.assertFalse(FixtureSite.objects.exists())
        self.assertEqual(apply_change(delete).status, ChangeOutcome.Status.APPLIED)


    def test_reconciler_retries_a_staged_record_when_its_optional_reference_arrives(self):
        dependency_id = uuid4()
        incoming = self.change(self.sender, {'name': 'Office', 'slug': 'office', 'group': str(dependency_id)})
        with patch.dict('site_sync.reconcile.DEFERRED_ADDRESS_FIELDS', {'dcim.site': {'group'}}):
            staged = apply_change(incoming)
        self.assertEqual(staged.status, ChangeOutcome.Status.PENDING)
        self.assertEqual(staged.reason, 'deferred_reference')
        self.assertIsNone(FixtureSite.objects.get(slug='office').group_id)

        group = FixtureSite.objects.create(name='Group', slug='group')
        SyncedRecord.objects.create(
            identity=dependency_id, owner=self.sender, model='dcim.sitegroup', local_id=group.pk, revision=uuid4(),
        )
        with patch('site_sync.reconcile.record_model', return_value=FixtureSite):
            call_command('reconcile_site_sync', stdout=StringIO())
        staged.refresh_from_db()
        self.assertEqual(staged.status, ChangeOutcome.Status.APPLIED)
        self.assertEqual(FixtureSite.objects.get(slug='office').group_id, group.pk)

    def test_custom_field_stages_only_optional_missing_references(self):
        from types import SimpleNamespace
        from .custom_fields import merge_values
        from .exceptions import MissingDependency

        values = {'peer': ['object', ['dcim.site', str(uuid4())]]}
        field = SimpleNamespace(type='object', required=False, validate=lambda value: None)
        with (
            patch('site_sync.custom_fields.definitions', return_value={'peer': field}),
            patch('site_sync.custom_fields.related_label', return_value='dcim.site'),
        ):
            def missing(identity, label):
                raise MissingDependency('Missing referenced record.')

            record = SimpleNamespace(custom_field_data={'local': 'keep'})
            merged, deferred = merge_values(record, values, missing, {'dcim.site'}, defer_optional=True)
            self.assertTrue(deferred)
            self.assertEqual(merged, {'local': 'keep'})
            field.required = True
            with self.assertRaises(MissingDependency):
                merge_values(record, values, missing, {'dcim.site'}, defer_optional=True)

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

    def test_signed_pull_returns_owner_changes_for_enabled_two_way_peer_only(self):
        master, token = uuid4(), 'test-pull-key'
        self.sender.two_way = True
        self.sender.save()
        incoming = self.change(self.sender, {'name': 'Site', 'slug': 'site'})
        apply_change(incoming)
        FixtureSite.objects.update(description='Changed in Master')
        body = canonical({'revisions': {str(incoming.record_id): str(incoming.revision)}})
        factory = RequestFactory()
        for peer, expected in ((self.other, False), (self.sender, True)):
            envelope = SyncEnvelope.sign(
                token.encode(), peer.pk, master, uuid4(), SyncDirection.PULL,
                int(timezone.now().timestamp()), body,
            )
            request = factory.post('/api/site-sync/pull/', body, content_type='application/json',
                                   secure=True, headers=headers_for(envelope))
            with override_settings(
                SITE_SYNC_IDENTITY=master, SITE_SYNC_PEER_KEYS={str(peer.pk): token},
            ), patch('site_sync.pull.record_model', return_value=FixtureSite):
                response = pull(request)
            self.assertEqual(response.status_code, 200)
            changes = json.loads(response.content)['changes']
            self.assertEqual(bool(changes), expected)
            if expected:
                self.assertEqual(changes[0]['values']['description'], 'Changed in Master')

    def test_pull_continues_same_page_when_byte_limit_splits_response(self):
        master, token = uuid4(), 'test-pull-key'
        self.sender.two_way = self.sender.share_inventory = True
        self.sender.save()
        expected = set()
        for number in range(3):
            site = FixtureSite.objects.create(name=f'Site {number}', slug=f'site-{number}', description='آ' * 100)
            identity = uuid4()
            expected.add(str(identity))
            SyncedRecord.objects.create(
                identity=identity, owner=self.other, model='dcim.site', local_id=site.pk, revision=uuid4(), snapshot={},
            )
        received = []
        offset = 0
        with override_settings(
            SITE_SYNC_IDENTITY=master, SITE_SYNC_PEER_KEYS={str(self.sender.pk): token},
        ), patch('site_sync.pull.record_model', return_value=FixtureSite), patch('site_sync.pull.MAX_BATCH_BYTES', 1500):
            for _ in range(3):
                message, body, headers = pull_request(self.sender.pk, master, token, {}, offset=offset)
                response = pull(RequestFactory().post(
                    '/api/site-sync/pull/', body, content_type='application/json', secure=True, headers=headers,
                ))
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(len(response.content), 1500)
                data = json.loads(response.content)
                verify_pull_response(self.sender.pk, master, token, message, data, response.headers)
                received.extend(change['identity'] for change in data['changes'])
                offset = data['next_offset']
                if offset is None:
                    break
        self.assertIsNone(offset)
        self.assertCountEqual(received, expected)

    def test_pull_preserves_unsent_local_change(self):
        source, master, version = uuid4(), uuid4(), uuid4()
        fields = ('name', 'slug', 'status', 'description', 'facility', 'physical_address', 'shipping_address',
                  'region', 'group', 'tenant')
        record = FixtureSite.objects.create(name='Office', slug='office')
        baseline = {field: getattr(record, field) for field in fields}
        identity = str(uuid4())
        state = OutgoingState.objects.create(
            recipient=master, acknowledged={identity: {'revision': str(version), 'digest': digest(baseline)}},
        )
        update = {'changes': [{
            'identity': identity, 'model': 'dcim.site', 'base_revision': str(version), 'revision': str(uuid4()),
            'values': baseline | {'description': 'Master edit'},
        }]}
        known = {identity: ('dcim.site', record.pk)}
        with patch('site_sync.pull.record_model', return_value=FixtureSite):
            record.description = 'Unsent Slave edit'
            record.save()
            self.assertEqual(accept_pull(source, master, update, known), 0)
            record.refresh_from_db()
            self.assertEqual(record.description, 'Unsent Slave edit')
            record.description = ''
            record.save()
            self.assertEqual(accept_pull(source, master, update, known), 1)
        record.refresh_from_db()
        state.refresh_from_db()
        self.assertEqual(record.description, 'Master edit')
        self.assertEqual(state.acknowledged[identity]['revision'], update['changes'][0]['revision'])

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
            'site_sync.transport.MODELS',
            {'dcim.site': (('name', 'slug'), {})},
        ), patch(
            'site_sync.transport.record_model', return_value=FixtureSite,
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
