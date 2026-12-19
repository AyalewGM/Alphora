"""Opt-in proof-bound checkpoint gate adapter; no runtime integration.

The transport must independently authenticate callers, execute durable CAS
outside the provider restore domain, and return proof of the exact durable
result. The verifier and identity MUST be provisioned by a trusted composition
root outside that domain, never taken from a request or from the transport.
This adapter does not implement cryptography, provisioning, independent
storage, or recovery. A compromised verifier/authority remains out of scope.
"""
from secrets import token_hex
from threading import Lock

from .session_authority_contract import _canonical
from .session_authority_checkpoint_admission import CheckpointTicket
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


def checkpoint_reply_bytes(identity, challenge, claim, *, successor=None):
    """Canonical proof transcript; BEGIN and CONFIRM are separate domains."""
    if type(identity) is not CombinedCheckpointIdentity:
        raise ValueError("CHECKPOINT_PROOF_IDENTITY")
    if type(claim) is not CheckpointTicket:
        raise ValueError("CHECKPOINT_PROOF_CLAIM")
    claim.validate()
    _digest(challenge)
    fields = [identity.fields(), challenge, claim.ticket,
              claim.revision, claim.expected_digest]
    if successor is None:
        return _canonical(["alphora.checkpoint-begin-reply.v1", fields])
    return _canonical(["alphora.checkpoint-confirm-reply.v1", fields,
                       claim.revision + 1, _digest(successor)])


class ProofBoundCheckpointGate:
    """Adapt a proof-producing gate to CheckpointAdmissionGate.

    Both responses must be authenticated under the independently pinned
    identity, with a fresh locally generated challenge. An unverified or
    ambiguous response poisons this instance; no retry/reset is provided.
    A live instance also pins the last confirmed revision and digest:
    a freshly authenticated but contradictory BEGIN cannot authorize work.
    A second writer advancing the authority is likewise an unresolved conflict.
    Cold recovery still requires the independent authority to retain its
    pending/committed state and reconcile ambiguity before accepting work.
    Proof of a response is not proof that the service actually retains its
    state across restoration; that is a separate deployment requirement.
    """
    def __init__(self, transport, *, pinned_identity, verify_proof):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("CHECKPOINT_PROOF_IDENTITY")
        pinned_identity.fields()
        if not callable(verify_proof):
            raise ValueError("CHECKPOINT_PROOF_VERIFIER")
        self._identity = pinned_identity
        self._transport = transport
        self._verify = verify_proof
        self._lock = Lock()
        self._unresolved = False
        self._claim = None
        self._confirmed = None

    def _authority(self, authority_id):
        if _digest(authority_id) != self._identity.authority_id:
            raise ValueError("CHECKPOINT_PROOF_AUTHORITY")

    def _authenticate(self, message, proof):
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or self._verify(self._identity.gate_identity_digest,
                                message, proof) is not True):
            raise ValueError("CHECKPOINT_PROOF_UNAUTHENTICATED")

    def begin_checkpoint(self, authority_id):
        self._authority(authority_id)
        with self._lock:
            if self._unresolved:
                raise ValueError("CHECKPOINT_PROOF_UNRESOLVED")
            # A failed or ambiguous BEGIN may already have persisted PENDING.
            self._unresolved = True
            challenge = token_hex(32)
            claim, proof = self._transport.begin(self._identity, challenge)
            message = checkpoint_reply_bytes(self._identity, challenge, claim)
            self._authenticate(message, proof)
            if (self._confirmed is not None
                    and (claim.revision, claim.expected_digest) != self._confirmed):
                # Even a valid proof with a fresh challenge may describe a
                # restored or independently advanced authority. Do not enter
                # the financial store or attempt to clear the pending ticket.
                raise ValueError("CHECKPOINT_PROOF_CONTINUITY_MISMATCH")
            self._claim = claim
            return claim

    def confirm_checkpoint(self, authority_id, claim, successor_digest):
        self._authority(authority_id)
        with self._lock:
            if (not self._unresolved or self._claim is None
                    or type(claim) is not CheckpointTicket
                    or claim != self._claim):
                raise ValueError("CHECKPOINT_PROOF_UNRESOLVED")
            # Consume the local claim before the attempt; even a malformed
            # successor or an ambiguous confirmation cannot be retried here.
            self._claim = None
            challenge = token_hex(32)
            message = checkpoint_reply_bytes(self._identity, challenge, claim,
                                             successor=_digest(successor_digest))
            proof = self._transport.confirm(self._identity, challenge, claim,
                                            successor_digest)
            self._authenticate(message, proof)
            self._confirmed = (claim.revision + 1, successor_digest)
            self._unresolved = False
            return True
