"""Offline checkpoint write-ahead intent ordering; no runtime integration.

The journal must be durably retained outside the provider restoration domain,
authenticated and serialized with all other admissions. The supplied gate must
authenticate exact replies. This wrapper does not provision either service,
recover an unresolved attempt, or grant permission to resume.
"""
from contextlib import contextmanager
from secrets import token_hex
from typing import Protocol

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


class CheckpointIntentJournal(Protocol):
    """Durable CAS operations; return True only after durable confirmation.

    start reserves one fresh attempt only if no unresolved attempt exists.
    bind retains the exact authenticated claim; prepare retains the intended
    successor before provider commit. complete retains confirmed evidence
    and allows a subsequent start only after authenticated gate confirmation.
    Missing, corrupt, foreign or restored state must fail closed. No expiry,
    replacement or automatic initialization/reset is allowed.
    """

    def start(self, identity, attempt: str) -> bool: ...
    def bind(self, identity, attempt: str, claim: CheckpointTicket) -> bool: ...
    def prepare(self, identity, attempt: str, claim: CheckpointTicket,
                successor: str) -> bool: ...
    def complete(self, identity, attempt: str, claim: CheckpointTicket,
                 successor: str) -> bool: ...


class IntentGuardedCheckpointStore:
    """Retain recovery inputs before each potentially irreversible effect.

    Unknown BEGIN leaves an unresolved attempt even without a ticket.
    A prepared successor is only evidence of intention, not of commit.
    No exception path clears the journal. The provider transaction must
    rollback on error and cannot suppress exceptions or mutate after digest.
    """

    def __init__(self, store, gate, journal: CheckpointIntentJournal, *,
                 pinned_identity):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("CHECKPOINT_INTENT_IDENTITY")
        pinned_identity.fields()
        self._identity = pinned_identity
        self._store, self._gate, self._journal = store, gate, journal

    @staticmethod
    def _require(result):
        if result is not True:
            raise ValueError("CHECKPOINT_INTENT_NOT_CONFIRMED")

    def _begin(self, identity, attempt):
        return self._gate.begin_checkpoint(identity.authority_id)

    def _confirm(self, identity, attempt, claim, successor):
        return self._gate.confirm_checkpoint(identity.authority_id, claim, successor)

    @contextmanager
    def transaction(self):
        identity = self._identity
        attempt = token_hex(32)
        self._require(self._journal.start(identity, attempt))
        claim = self._begin(identity, attempt)
        if type(claim) is not CheckpointTicket:
            raise ValueError("CHECKPOINT_INTENT_CLAIM")
        claim.validate()
        self._require(self._journal.bind(identity, attempt, claim))
        successor = None
        with self._store.transaction() as tx:
            if _digest(tx.checkpoint_digest()) != claim.expected_digest:
                raise ValueError("CHECKPOINT_INTENT_RESTORE_MISMATCH")
            yield tx
            candidate = _digest(tx.checkpoint_digest())
            self._require(self._journal.prepare(identity, attempt, claim,
                                                candidate))
            successor = candidate
        if successor is None:
            raise ValueError("CHECKPOINT_INTENT_TRANSACTION_INCOMPLETE")
        self._require(self._confirm(identity, attempt, claim, successor))
        self._require(self._journal.complete(identity, attempt, claim,
                                             successor))
