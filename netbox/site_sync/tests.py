import json
from uuid import uuid4

from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from core.site_sync import SyncDirection, SyncEnvelope

from .models import IncomingChange, Peer, Receipt, ReceiveError
from .views import inbox


class SiteSyncInboxTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.sender, self.recipient = uuid4(), uuid4()
        self.secret = 'test-only-signing-secret'
        Peer.objects.create(identity=self.sender, name='Test data center', two_way=True)
        configuration = override_settings(
            SITE_SYNC_MODE='master', SITE_SYNC_IDENTITY=self.recipient,
            SITE_SYNC_PEER_KEYS={str(self.sender): self.secret},
        )
        configuration.enable()
        self.addCleanup(configuration.disable)
        self.change = {
            'record_id': str(uuid4()),
            'revision': str(uuid4()),
            'base_revision': None,
            'model': 'dcim.site',
            'deleted': False,
            'values': {'name': 'Test Site'},
        }

    def send(self, changes, *, sender=None, secret=None, message_id=None, secure=True):
        body = json.dumps({'changes': changes}).encode()
        envelope = SyncEnvelope.sign(
            (secret or self.secret).encode(), sender or self.sender, self.recipient, message_id or uuid4(),
            SyncDirection.PUSH, int(timezone.now().timestamp()), body,
        )
        request = self.factory.post(
            '/api/site-sync/inbox/', body, content_type='application/json', secure=secure,
            headers={
                'X-Sync-Sender': str(envelope.sender),
                'X-Sync-Recipient': str(envelope.recipient),
                'X-Sync-Message': str(envelope.message_id),
                'X-Sync-Time': str(envelope.timestamp),
                'X-Sync-Signature': envelope.signature,
            },
        )
        return inbox(request)

    def test_receipt_is_durable_and_retries_do_not_duplicate_changes(self):
        message_id = uuid4()
        self.assertEqual(self.send([self.change], message_id=message_id).status_code, 202)
        self.assertEqual(self.send([self.change], message_id=message_id).status_code, 200)
        self.assertEqual(self.send([self.change], message_id=message_id).status_code, 200)
        self.assertEqual(Receipt.objects.count(), 1)
        self.assertTrue(Receipt.objects.get().two_way)
        self.assertEqual(IncomingChange.objects.get().values, {'name': 'Test Site'})
        self.assertEqual(self.send([], message_id=message_id).status_code, 409)
        self.assertEqual(self.send([self.change]).status_code, 409)
        self.assertEqual(Receipt.objects.count(), 1)

    def test_unrecognized_peer_wrong_token_and_excluded_models_are_rejected(self):
        self.assertEqual(self.send([], sender=uuid4()).status_code, 403)
        self.assertEqual(self.send([], secret='wrong-secret').status_code, 403)
        self.assertEqual(self.send([self.change | {'model': 'users.token'}]).status_code, 400)
        self.assertEqual(self.send([self.change | {'values': {'token': 'not-operational'}}]).status_code, 400)
        self.assertEqual(
            set(ReceiveError.objects.values_list('code', flat=True)),
            {'unknown_peer', 'invalid_authentication', 'invalid_payload'},
        )
        self.assertFalse(Receipt.objects.exists())

    def test_vlan_group_receipt_accepts_ranges_and_rejects_malformed_bounds(self):
        group = self.change | {
            'model': 'ipam.vlangroup',
            'values': {'name': 'Operations', 'vid_ranges': [[20, 40], [100, 200]]},
        }
        malformed = group | {'values': {'vid_ranges': [[40, 20]]}}
        self.assertEqual(self.send([malformed]).status_code, 400)
        self.assertEqual(self.send([group]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, group['values'])

    def test_wireless_inventory_is_accepted_without_authentication_settings(self):
        lan = self.change | {'model': 'wireless.wirelesslan', 'values': {'ssid': 'Test WLAN'}}
        payload_with_key = lan | {'values': lan['values'] | {'auth_psk': 'local-fixture-secret'}}
        self.assertEqual(self.send([payload_with_key]).status_code, 400)
        self.assertEqual(self.send([lan]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, {'ssid': 'Test WLAN'})

    def test_custom_field_payload_accepts_a_scalar_and_rejects_local_object_ids(self):
        object_reference = self.change | {'values': {'custom_fields': {'related_device': ['object', 15]}}}
        self.assertEqual(self.send([object_reference]).status_code, 400)
        scalar = self.change | {'values': {'custom_fields': {'reference': ['text', 'OPS-42']}}}
        self.assertEqual(self.send([scalar]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, scalar['values'])

    def test_custom_field_payload_accepts_json_and_synchronized_object_ids(self):
        target = str(uuid4())
        change = self.change | {'values': {'custom_fields': {
            'payload': ['json', {'status': 'ready', 'ports': [1, 2]}],
            'related': ['object', ['dcim.site', target]],
            'related_many': ['multiobject', ['dcim.site', [target]]],
        }}}
        self.assertEqual(self.send([change]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, change['values'])

    def test_rack_reservation_receipt_accepts_units_and_excludes_user_ids(self):
        reservation = self.change | {'model': 'dcim.rackreservation', 'values': {'units': [2, 4]}}
        self.assertEqual(self.send([reservation | {'values': {'units': [2, 2]}}]).status_code, 400)
        self.assertEqual(self.send([reservation | {'values': {'units': [2], 'user': 12}}]).status_code, 400)
        self.assertEqual(self.send([reservation]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, reservation['values'])

    def test_fhrp_inventory_excludes_authentication_keys(self):
        group = self.change | {'model': 'ipam.fhrpgroup', 'values': {'group_id': 74, 'protocol': 'vrrp3'}}
        with_key = group | {'values': group['values'] | {'auth_key': 'fixture-only'}}
        self.assertEqual(self.send([with_key]).status_code, 400)
        self.assertEqual(self.send([group]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, group['values'])

    @override_settings(FIELD_CHOICES={})
    def test_service_receipt_validates_protocol_and_port_mappings(self):
        service = self.change | {'model': 'ipam.service', 'values': {'port_mappings': ['tcp/443', 'udp/443']}}
        malformed = service | {'values': {'port_mappings': ['tcp/65536']}}
        self.assertEqual(self.send([malformed]).status_code, 400)
        self.assertEqual(self.send([service]).status_code, 202)
        self.assertEqual(IncomingChange.objects.get().values, service['values'])

    def test_insecure_and_standalone_requests_are_rejected(self):
        self.assertEqual(self.send([], secure=False).status_code, 400)
        with override_settings(SITE_SYNC_MODE='standalone'):
            self.assertEqual(self.send([]).status_code, 404)
        self.assertFalse(Receipt.objects.exists())
