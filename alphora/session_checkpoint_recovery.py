"""Read-only recovery evidence for an ambiguous checkpoint confirmation.

No admission, release, repair, reset, or runtime call site. A trusted
composition root must supply the pinned identity, verifier and independently
retained original claim/intended successor. The provider digest must come from
a fenced, durable read, not a request. This point-in-time assessment is NOT
permission to resume; it cannot establish independent storage or prevent a
subsequent race. Unknown BEGIN outcomes without a retained claim stay blocked.
"""
from dataclasses import dataclass
from enum import Enum
from secrets import token_hex

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_authority_contract import _canonical
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


class RecoveryFinding(Enum):
    PENDING_PREDECESSOR = "pending_predecessor"
    PENDING_SUCCESSOR = "pending_successor"
    PENDING_INDETERMINATE = "pending_indeterminate"
    CONFIRMED_MATCH = "confirmed_match"


@dataclass(frozen=True)
class RecoveryObservation:
    claim: CheckpointTicket
    state: str
    retained_revision: int
    retained_digest: str

    def validate(self):
        if type(self.claim) is not CheckpointTicket:
            raise ValueError("CHECKPOINT_RECOVERY_CLAIM")
        self.claim.validate()
        _digest(self.retained_digest)
        if type(self.retained_revision) is not int:
            raise ValueError("CHECKPOINT_RECOVERY_REVISION")
        if self.state == "PENDING":
            if (self.retained_revision != self.claim.revision
                    or self.retained_digest != self.claim.expected_digest):
                raise ValueError("CHECKPOINT_RECOVERY_PENDING_STATE")
        elif self.state == "CONFIRMED":
            if self.retained_revision != self.claim.revision + 1:
                raise ValueError("CHECKPOINT_RECOVERY_REVISION")
        else:
            raise ValueError("CHECKPOINT_RECOVERY_STATE")


def recovery_reply_bytes(identity, challenge, observation):
    if type(identity) is not CombinedCheckpointIdentity:
        raise ValueError("CHECKPOINT_RECOVERY_IDENTITY")
    if type(observation) is not RecoveryObservation:
        raise ValueError("CHECKPOINT_RECOVERY_OBSERVATION")
    observation.validate()
    claim = observation.claim
    return _canonical(["alphora.checkpoint-recovery-reply.v1",
                       identity.fields(), _digest(challenge), claim.ticket,
                       claim.revision, claim.expected_digest,
                       observation.state, observation.retained_revision,
                       observation.retained_digest])


def inspect_checkpoint_recovery(transport, *, pinned_identity, verify_proof,
                                original_claim, intended_successor,
                                provider_digest):
    """Classify exact durable evidence; never mutate or authorize execution.

    CONFIRMED requires the authority's receipt for the exact ticket AND its
    current retained checkpoint (not merely a historical receipt). PENDING
    stays quarantined even when the provider appears to match. No-op changes
    cannot distinguish before/after commits by digest alone.
    """
    if type(pinned_identity) is not CombinedCheckpointIdentity:
        raise ValueError("CHECKPOINT_RECOVERY_IDENTITY")
    pinned_identity.fields()
    if not callable(verify_proof):
        raise ValueError("CHECKPOINT_RECOVERY_VERIFIER")
    if type(original_claim) is not CheckpointTicket:
        raise ValueError("CHECKPOINT_RECOVERY_CLAIM")
    original_claim.validate()
    successor = _digest(intended_successor)
    actual = _digest(provider_digest)
    challenge = token_hex(32)
    observation, proof = transport.inspect_recovery(
        pinned_identity, challenge, original_claim)
    message = recovery_reply_bytes(pinned_identity, challenge, observation)
    if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
            or verify_proof(pinned_identity.gate_identity_digest,
                            message, proof) is not True):
        raise ValueError("CHECKPOINT_RECOVERY_UNAUTHENTICATED")
    if observation.claim != original_claim:
        raise ValueError("CHECKPOINT_RECOVERY_FOREIGN_CLAIM")
    if observation.state == "CONFIRMED":
        if observation.retained_digest != successor or actual != successor:
            raise ValueError("CHECKPOINT_RECOVERY_MISMATCH")
        return RecoveryFinding.CONFIRMED_MATCH
    before = actual == original_claim.expected_digest
    after = actual == successor
    if before and after:
        return RecoveryFinding.PENDING_INDETERMINATE
    if before:
        return RecoveryFinding.PENDING_PREDECESSOR
    if after:
        return RecoveryFinding.PENDING_SUCCESSOR
    raise ValueError("CHECKPOINT_RECOVERY_MISMATCH")
