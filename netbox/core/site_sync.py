"""Authentication and revision checks for inter-site synchronization."""

import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from hashlib import sha256
from uuid import UUID


class InvalidSyncEnvelope(ValueError):
    """The message cannot be accepted from the authenticated peer."""


class SyncDirection(Enum):
    PUSH = 'push'
    PULL = 'pull'


@dataclass(frozen=True, slots=True)
class SyncEnvelope:
    sender: UUID
    recipient: UUID
    message_id: UUID
    direction: SyncDirection
    timestamp: int
    signature: str

    def signing_bytes(self, body: bytes) -> bytes:
        return '\n'.join((
            'sima-negar-site-sync/v1',
            str(self.sender),
            str(self.recipient),
            str(self.message_id),
            self.direction.value,
            str(self.timestamp),
            sha256(body).hexdigest(),
        )).encode('ascii')

    @classmethod
    def sign(
        cls, token: bytes, sender: UUID, recipient: UUID, message_id: UUID,
        direction: SyncDirection, timestamp: int, body: bytes,
    ) -> 'SyncEnvelope':
        unsigned = cls(sender, recipient, message_id, direction, timestamp, '')
        signature = hmac.digest(token, unsigned.signing_bytes(body), 'sha256').hex()
        return cls(sender, recipient, message_id, direction, timestamp, signature)

    def verify(
        self, token: bytes, sender: UUID, recipient: UUID, direction: SyncDirection,
        body: bytes, now: datetime, max_age: timedelta,
    ) -> None:
        """Authenticate the batch. The receiver must deduplicate its ID transactionally."""
        if not token or self.sender != sender or self.recipient != recipient or self.direction != direction:
            raise InvalidSyncEnvelope('Unexpected synchronization peer or direction.')
        if abs(now.timestamp() - self.timestamp) > max_age.total_seconds():
            raise InvalidSyncEnvelope('Synchronization message outside its validity window.')
        try:
            actual = bytes.fromhex(self.signature)
        except ValueError as exc:
            raise InvalidSyncEnvelope('Invalid synchronization signature.') from exc
        expected = hmac.digest(token, self.signing_bytes(body), 'sha256')
        if not hmac.compare_digest(expected, actual):
            raise InvalidSyncEnvelope('Invalid synchronization signature.')


class RevisionDecision(Enum):
    APPLY = 'apply'
    ALREADY_APPLIED = 'already_applied'
    CONFLICT = 'conflict'


def evaluate_revision(
    current: UUID | None, incoming_base: UUID | None, incoming_revision: UUID,
) -> RevisionDecision:
    """Check a change against the current revision, including revisions for deleted records."""
    if current == incoming_revision:
        return RevisionDecision.ALREADY_APPLIED
    if current == incoming_base:
        return RevisionDecision.APPLY
    return RevisionDecision.CONFLICT


def receipt_signature(key: bytes, master: UUID, slave: UUID, message: UUID, digest: str, count: int) -> str:
    payload = f'sima-negar-site-sync/receipt/v1\n{master}\n{slave}\n{message}\n{digest}\n{count}'
    return hmac.digest(key, payload.encode('ascii'), 'sha256').hex()
