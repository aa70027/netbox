from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from uuid import uuid4

from core.site_sync import InvalidSyncEnvelope, RevisionDecision, SyncDirection, SyncEnvelope, evaluate_revision


class SyncEnvelopeTest(TestCase):
    def test_authentication_binds_payload_and_routing(self):
        sender, recipient, message_id = uuid4(), uuid4(), uuid4()
        token = b'example-test-secret'
        now = datetime(2026, 12, 3, tzinfo=UTC)
        timeout = timedelta(minutes=10)
        body = b'{"records":[]}'
        direction = SyncDirection.PUSH
        envelope = SyncEnvelope.sign(token, sender, recipient, message_id, direction, int(now.timestamp()), body)

        envelope.verify(token, sender, recipient, direction, body, now, timeout)

        invalid = (
            (envelope, token, sender, recipient, direction, b'{}', now),
            (envelope, b'invalid', sender, recipient, direction, body, now),
            (envelope, token, uuid4(), recipient, direction, body, now),
            (envelope, token, sender, uuid4(), direction, body, now),
            (envelope, token, sender, recipient, SyncDirection.PULL, body, now),
            (replace(envelope, message_id=uuid4()), token, sender, recipient, direction, body, now),
            (envelope, token, sender, recipient, direction, body, now + timeout * 2),
        )
        for message, key, source, target, flow, payload, received_at in invalid:
            with self.subTest(message=message):
                with self.assertRaises(InvalidSyncEnvelope):
                    message.verify(key, source, target, flow, payload, received_at, timeout)

    def test_revision_conflict_and_retries(self):
        base, next_revision, alternate = uuid4(), uuid4(), uuid4()

        self.assertEqual(evaluate_revision(None, None, base), RevisionDecision.APPLY)
        self.assertEqual(evaluate_revision(base, base, next_revision), RevisionDecision.APPLY)
        self.assertEqual(evaluate_revision(next_revision, base, next_revision), RevisionDecision.ALREADY_APPLIED)
        self.assertEqual(evaluate_revision(alternate, base, next_revision), RevisionDecision.CONFLICT)
        self.assertEqual(evaluate_revision(base, None, next_revision), RevisionDecision.CONFLICT)
