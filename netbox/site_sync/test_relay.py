import json
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase, override_settings

from core.site_sync import receipt_signature

from .credentials import decrypt, encrypt, master_key, peer_key
from .models import OutgoingState, Peer, SlaveSettings
from .relay import complete_relay, prepare_relay
from .transport import encode
from .views import inbox


class RelayReceiptTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.slave, self.master, self.message = uuid4(), uuid4(), uuid4()
        self.key = 'test-only-receipt-secret'
        configuration = override_settings(
            SITE_SYNC_MODE='slave', SITE_SYNC_TRANSPORT='both', SITE_SYNC_IDENTITY=self.slave,
            SITE_SYNC_MASTER_IDENTITY=self.master, SITE_SYNC_MASTER_KEY=self.key,
            SITE_SYNC_MASTER_URLS=('https://master.example/api/site-sync/inbox/',),
        )
        configuration.enable()
        self.addCleanup(configuration.disable)
        OutgoingState.objects.create(recipient=self.master, pending_id=self.message)

    def request(self, payload, *, superuser=True):
        req = self.factory.post('/site-sync/relay/', json.dumps(payload), content_type='application/json', secure=True)
        req.user = SimpleNamespace(is_authenticated=True, is_superuser=superuser)
        return req

    def test_only_signed_receipt_records_delivery(self):
        reply = {'status': 'received', 'message_id': str(self.message), 'records': 0, 'proof': 'forged'}
        payload = {'message_id': str(self.message), 'receipt': reply}
        self.assertEqual(complete_relay(self.request(payload)).status_code, 409)
        self.assertIsNone(OutgoingState.objects.get().last_success)
        reply['proof'] = receipt_signature(
            self.key.encode(), self.master, self.slave, self.message, sha256(encode([])).hexdigest(), 0,
        )
        self.assertEqual(complete_relay(self.request(payload)).status_code, 204)
        self.assertIsNotNone(OutgoingState.objects.get().last_success)

    def test_browser_never_receives_token_and_non_admin_is_denied(self):
        with self.assertRaises(PermissionDenied):
            prepare_relay(self.request({}, superuser=False))
        response = prepare_relay(self.request({}))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.key.encode(), response.content)
        self.assertIn(b'X-Sync-Signature', response.content)

    def test_encrypted_tokens_and_key_rotation(self):
        secret = encrypt('secret-saved-in-the-web-form')
        self.assertNotIn('secret-saved-in-the-web-form', secret)
        Peer.objects.create(identity=self.slave, name='Test Peer', encrypted_key=secret)
        SlaveSettings.objects.create(
            pk=1, identity=self.slave, master_identity=self.master, encrypted_key=secret,
            master_urls=['https://master.example/api/site-sync/inbox/'],
        )
        from django.conf import settings
        previous = settings.SECRET_KEY
        with override_settings(SECRET_KEY='rotated-test-key', SECRET_KEY_FALLBACKS=[previous]):
            self.assertEqual(decrypt(secret), 'secret-saved-in-the-web-form')
            self.assertEqual(master_key(), peer_key(self.slave))

    @override_settings(SITE_SYNC_MODE='master', SITE_SYNC_RELAY_ORIGINS=('https://slave.example',))
    def test_preflight_is_limited_to_configured_origin(self):
        allowed = self.factory.options('/api/site-sync/inbox/', secure=True, headers={'Origin': 'https://slave.example'})
        denied = self.factory.options('/api/site-sync/inbox/', secure=True, headers={'Origin': 'https://other.example'})
        self.assertEqual(inbox(allowed).headers['Access-Control-Allow-Origin'], 'https://slave.example')
        self.assertEqual(inbox(denied).status_code, 403)
