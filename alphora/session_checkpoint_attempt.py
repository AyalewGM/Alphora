"""Inert attempt-correlated checkpoint admission and read-only inspection.

Authority must retain attempt and PENDING claim atomically and bind the same
attempt to confirmation. No retry, inference from absence, release or runtime
wiring. Transport, verifier and journal require independent provisioning.
"""
from secrets import token_hex
from threading import Lock

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_authority_contract import _canonical
from .session_checkpoint_intent import IntentGuardedCheckpointStore
from .session_checkpoint_recovery import RecoveryFinding
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


def attempt_reply_bytes(identity, attempt, challenge, claim, *, action,
                        successor=None):
    if type(identity) is not CombinedCheckpointIdentity:
        raise ValueError("CHECKPOINT_ATTEMPT_IDENTITY")
    if type(claim) is not CheckpointTicket:
        raise ValueError("CHECKPOINT_ATTEMPT_CLAIM")
    claim.validate()
    fields = [identity.fields(), _digest(attempt), _digest(challenge),
              claim.ticket, claim.revision, claim.expected_digest]
    if action in ("CONFIRM", "INSPECT_CONFIRMED"):
        fields.extend([claim.revision + 1, _digest(successor)])
    elif action not in ("BEGIN", "INSPECT_PENDING") or successor is not None:
        raise ValueError("CHECKPOINT_ATTEMPT_ACTION")
    return _canonical(["alphora.checkpoint-attempt-reply.v1", action, fields])


class CorrelatedCheckpointGate:
    def __init__(self, transport, *, pinned_identity, verify_proof):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("CHECKPOINT_ATTEMPT_IDENTITY")
        pinned_identity.fields()
        if not callable(verify_proof):
            raise ValueError("CHECKPOINT_ATTEMPT_VERIFIER")
        self._identity = pinned_identity
        self._transport = transport
        self._verify = verify_proof
        self._lock = Lock()
        self._unresolved = False
        self._bound = None

    def _check(self, identity, attempt):
        if type(identity) is not CombinedCheckpointIdentity or identity != self._identity:
            raise ValueError("CHECKPOINT_ATTEMPT_IDENTITY")
        return _digest(attempt)

    def _authenticate(self, message, proof):
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or self._verify(self._identity.gate_identity_digest,
                                message, proof) is not True):
            raise ValueError("CHECKPOINT_ATTEMPT_UNAUTHENTICATED")

    def begin_attempt(self, identity, attempt):
        attempt = self._check(identity, attempt)
        with self._lock:
            if self._unresolved:
                raise ValueError("CHECKPOINT_ATTEMPT_UNRESOLVED")
            self._unresolved = True
            challenge = token_hex(32)
            claim, proof = self._transport.begin_attempt(identity, attempt, challenge)
            self._authenticate(attempt_reply_bytes(identity, attempt, challenge,
                                                   claim, action="BEGIN"), proof)
            self._bound = (attempt, claim)
            return claim

    def confirm_attempt(self, identity, attempt, claim, successor):
        attempt = self._check(identity, attempt)
        with self._lock:
            if (not self._unresolved or self._bound is None
                    or type(claim) is not CheckpointTicket
                    or self._bound != (attempt, claim)):
                raise ValueError("CHECKPOINT_ATTEMPT_UNRESOLVED")
            self._bound = None
            challenge = token_hex(32)
            message = attempt_reply_bytes(identity, attempt, challenge, claim,
                                          action="CONFIRM", successor=successor)
            proof = self._transport.confirm_attempt(identity, attempt, challenge,
                                                     claim, successor)
            self._authenticate(message, proof)
            self._unresolved = False
            return True

    def inspect_pending_attempt(self, identity, retained_started_attempt):
        """Return evidence only for a separately retained STARTED marker.

        The authority must return its current PENDING claim for this exact
        attempt, never historical evidence. Missing or ambiguous state fails
        closed. Inspection never binds the journal or changes admission state.
        """
        attempt = self._check(identity, retained_started_attempt)
        with self._lock:
            challenge = token_hex(32)
            claim, proof = self._transport.inspect_pending_attempt(
                identity, attempt, challenge)
            self._authenticate(attempt_reply_bytes(identity, attempt, challenge,
                                                   claim, action="INSPECT_PENDING"),
                               proof)
            return claim


    def inspect_confirmed_attempt(self, identity, retained_attempt, *,
                                  original_claim, intended_successor,
                                  provider_digest):
        """Read-only evidence for an exact independently retained PREPARED intent.

        The transport must attest to the current authority revision and digest,
        with no pending claim, as well as the historical attempt receipt.
        Provider digest must be obtained under a trusted durable read fence.
        Never binds an attempt, clears quarantine or grants execution rights.
        """
        attempt = self._check(identity, retained_attempt)
        if type(original_claim) is not CheckpointTicket:
            raise ValueError("CHECKPOINT_ATTEMPT_CLAIM")
        original_claim.validate()
        successor = _digest(intended_successor)
        if _digest(provider_digest) != successor:
            raise ValueError("CHECKPOINT_ATTEMPT_RECOVERY_MISMATCH")
        with self._lock:
            challenge = token_hex(32)
            claim, retained_successor, proof = (
                self._transport.inspect_confirmed_attempt(
                    identity, attempt, challenge))
            message = attempt_reply_bytes(
                identity, attempt, challenge, claim,
                action="INSPECT_CONFIRMED", successor=retained_successor)
            self._authenticate(message, proof)
            if claim != original_claim or retained_successor != successor:
                raise ValueError("CHECKPOINT_ATTEMPT_RECOVERY_MISMATCH")
            return RecoveryFinding.CONFIRMED_MATCH


    def inspect_confirmed_attempt_fenced(self, identity, retained_attempt, *,
                                         original_claim, intended_successor,
                                         provider_store):
        """Observe a joint point-in-time snapshot, never recovery permission.

        Trusted composition must supply a provider transaction that excludes
        every provider writer until exit, and a transport that signs only its
        current committed authority state under its own serialization fence.
        No caller-supplied digest; the provider stays fenced through proof
        verification. Locks need not remain held after this observation;
        the returned finding is NOT valid for subsequent admission or release.
        No mutation, journal completion or operational wiring occurs here.
        """
        self._check(identity, retained_attempt)
        finding = None
        with provider_store.transaction() as tx:
            finding = self.inspect_confirmed_attempt(
                identity, retained_attempt, original_claim=original_claim,
                intended_successor=intended_successor,
                provider_digest=tx.checkpoint_digest())
        if finding is not RecoveryFinding.CONFIRMED_MATCH:
            raise ValueError("CHECKPOINT_ATTEMPT_RECOVERY_INCOMPLETE")
        return finding


class CorrelatedIntentGuardedStore(IntentGuardedCheckpointStore):
    """Require the correlated adapter; no fallback to legacy BEGIN."""
    def __init__(self, store, gate, journal, *, pinned_identity):
        if type(gate) is not CorrelatedCheckpointGate or gate._identity != pinned_identity:
            raise ValueError("CHECKPOINT_ATTEMPT_GATE")
        super().__init__(store, gate, journal, pinned_identity=pinned_identity)

    def _begin(self, identity, attempt):
        return self._gate.begin_attempt(identity, attempt)

    def _confirm(self, identity, attempt, claim, successor):
        return self._gate.confirm_attempt(identity, attempt, claim, successor)
