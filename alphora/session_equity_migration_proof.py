"""Offline proof-bound guarded migration protocol (#42).

This adapter does not authenticate or administer an authority itself. The pinned
verifier, identity and plan must come from a trusted independent composition
root. The transport must atomically retain PENDING before replying and block
*all* admission (both schema versions) until exact durable confirmation. No
expiry, fallback, provisioning, runtime wiring, or recovery is provided.
"""
from dataclasses import dataclass
from secrets import token_hex
from threading import Lock

from .session_authority_contract import _canonical
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


@dataclass(frozen=True)
class GuardedMigrationPlan:
    identity: CombinedCheckpointIdentity
    operation_id: str
    revision: int
    predecessor_schema_digest: str
    predecessor_digest: str
    successor_schema_digest: str
    successor_digest: str

    def fields(self):
        if type(self.identity) is not CombinedCheckpointIdentity:
            raise ValueError("MIGRATION_IDENTITY")
        if type(self.revision) is not int or not 0 <= self.revision < 2**63 - 1:
            raise ValueError("MIGRATION_REVISION")
        if (self.predecessor_schema_digest == self.successor_schema_digest
                or self.predecessor_digest == self.successor_digest):
            raise ValueError("MIGRATION_DISTINCT_VERSIONS")
        return [self.identity.fields(), _digest(self.operation_id), self.revision,
                ["v1", _digest(self.predecessor_schema_digest),
                 _digest(self.predecessor_digest)],
                ["v2", _digest(self.successor_schema_digest),
                 _digest(self.successor_digest)]]


def migration_reply_bytes(plan, challenge, *, phase):
    if type(plan) is not GuardedMigrationPlan:
        raise ValueError("MIGRATION_PLAN")
    if type(phase) is not str or phase not in ("PENDING", "CONFIRMED"):
        raise ValueError("MIGRATION_PHASE")
    return _canonical(["alphora.guarded-migration-reply.v1", phase,
                       _digest(challenge), plan.fields(),
                       plan.revision + int(phase == "CONFIRMED")])


class ProofBoundGuardedMigration:
    """One-shot offline protocol adapter, not a durable authority or owner.

    BEGIN must CAS the independently retained v1 state to PENDING, and
    CONFIRM must CAS that exact claim to v2 at revision+1. The owner must
    hold the same serialized writer across staging and actual durable commit,
    and independently verify that commit before asking for confirmation.
    A proof binds the authority response; it cannot prove its storage is
    rollback-resistant. Any ambiguous response consumes this instance.
    Cold restart must reconcile with the independent authority, not retry
    from locally inferred schema or digest.
    """
    def __init__(self, transport, *, pinned_plan, verify_proof):
        if type(pinned_plan) is not GuardedMigrationPlan or not callable(verify_proof):
            raise ValueError("MIGRATION_PIN_REQUIRED")
        pinned_plan.fields()
        self._plan = pinned_plan
        self._transport = transport
        self._verify = verify_proof
        self._lock = Lock()
        self._phase = "NEW"

    def _authenticate(self, challenge, phase, proof):
        message = migration_reply_bytes(self._plan, challenge, phase=phase)
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or self._verify(self._plan.identity.gate_identity_digest,
                                message, proof) is not True):
            raise ValueError("MIGRATION_UNAUTHENTICATED")

    def begin(self):
        with self._lock:
            if self._phase != "NEW":
                raise ValueError("MIGRATION_UNRESOLVED")
            self._phase = "UNRESOLVED"
            challenge = token_hex(32)
            proof = self._transport.begin_migration(self._plan, challenge)
            self._authenticate(challenge, "PENDING", proof)
            self._phase = "PENDING"
            return self._plan

    def confirm(self, *, observed_successor_digest):
        """Compare the pinned successor; caller owns durable commit evidence."""
        with self._lock:
            if self._phase != "PENDING":
                raise ValueError("MIGRATION_UNRESOLVED")
            self._phase = "UNRESOLVED"
            if _digest(observed_successor_digest) != self._plan.successor_digest:
                raise ValueError("MIGRATION_SUCCESSOR_MISMATCH")
            challenge = token_hex(32)
            proof = self._transport.confirm_migration(self._plan, challenge)
            self._authenticate(challenge, "CONFIRMED", proof)
            self._phase = "CONFIRMED"
            return True
