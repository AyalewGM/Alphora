"""Inert checkpoint-bound admission contract for P0 #42.

This is not a runtime gate or an authenticated witness. Every writer and
reader used for admission must share a separately administered gate. The
trusted store adapter must compute a canonical digest of ALL durable provider
state (including enrollment/generation, clock floor, challenges, operations,
and historical halt evidence) under the same serialized transaction lock.
A digest of a subset or a digest supplied by a request is not sufficient.
No provisioning, reset, recovery, signing, credentials or trading authority.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from .session_writer_fence import _digest


@dataclass(frozen=True)
class CheckpointTicket:
    ticket: str
    revision: int
    expected_digest: str

    def validate(self):
        _digest(self.ticket)
        _digest(self.expected_digest)
        if type(self.revision) is not int or not 0 <= self.revision < 2**63 - 1:
            raise ValueError("AUTHORITY_CHECKPOINT_REVISION_INVALID")


class CheckpointAdmissionGate(Protocol):
    def begin_checkpoint(self, authority_id: str) -> CheckpointTicket:
        """Durable CAS CLEAR to PENDING, binding exact retained checkpoint.

        Reject missing/corrupt/unavailable state; never initialize on read.
        Fresh ticket; retain revision and digest outside provider restore
        domain. No expiry or automatic release.
        """
        ...

    def confirm_checkpoint(self, authority_id: str, claim: CheckpointTicket,
                           successor_digest: str) -> bool:
        """Atomically CAS exact pending claim to CLEAR with revision + 1.

        Retain successor digest and monotonic revision durably before reply.
        Never clear a pending ticket alone. Reject replay, stale/foreign
        claims and revision exhaustion. Ambiguous reply is not success.
        The adapter owns authentication and rollback-resistant retention.
        """
        ...


class CheckpointGuardedProviderStore:
    """Separate, opt-in prototype; does not alter the existing wrapper.

    An older internally consistent provider snapshot must not enter the
    operation body even if the independent gate was CLEAR. A mismatch leaves
    the newly acquired ticket pending. The provider transaction adapter must
    not suppress errors or return before durable commit. The digest after
    the body must describe exactly what will be committed; no untracked
    writers or commit-time logical state changes are allowed.
    """
    def __init__(self, store, gate: CheckpointAdmissionGate, *, authority_id: str):
        self._authority_id = _digest(authority_id)
        self._store = store
        self._gate = gate

    @contextmanager
    def transaction(self):
        claim = self._gate.begin_checkpoint(self._authority_id)
        if type(claim) is not CheckpointTicket:
            raise ValueError("AUTHORITY_CHECKPOINT_CLAIM_INVALID")
        claim.validate()
        successor = None
        with self._store.transaction() as tx:
            if _digest(tx.checkpoint_digest()) != claim.expected_digest:
                raise ValueError("AUTHORITY_CHECKPOINT_RESTORE_MISMATCH")
            yield tx
            successor = _digest(tx.checkpoint_digest())
        if successor is None:
            raise ValueError("AUTHORITY_CHECKPOINT_TRANSACTION_INCOMPLETE")
        if self._gate.confirm_checkpoint(
                self._authority_id, claim, successor) is not True:
            raise ValueError("AUTHORITY_CHECKPOINT_CONFIRMATION_FAILED")
