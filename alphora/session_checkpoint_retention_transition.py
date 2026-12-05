"""Offline retention transition contract for #42 / #8.

No I/O, signing, authority provisioning or admission. A real adapter must
authenticate the independently retained floor and hold all writer fences
through comparison, durable CAS and recovery. A caller-provided or restored
floor is NOT trustworthy. Never infer an abort from absence or timeout.
"""
from dataclasses import dataclass, replace

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_authority_contract import _canonical
from .session_checkpoint_retained_outcome import retained_terminal_outcome_bytes
from .session_checkpoint_terminal_outcome import TerminalOutcome
from .session_combined_checkpoint import CombinedCheckpointIdentity

_ENROLLMENT_CHALLENGE = "0" * 64


@dataclass(frozen=True)
class RetentionEnrollment:
    identity: CombinedCheckpointIdentity
    provider: str
    retention: str
    attempt: str
    claim: CheckpointTicket

    def transcript(self, phase, successor, outcome):
        return retained_terminal_outcome_bytes(
            self.identity, self.provider, self.retention, self.attempt,
            _ENROLLMENT_CHALLENGE, self.claim, phase, successor, outcome)

    def key(self):
        if type(self.claim) is not CheckpointTicket:
            raise ValueError("RETENTION_CLAIM")
        return self.transcript(
            "BOUND", None, TerminalOutcome("ABORTED", self.claim.expected_digest))

    def storage_slot(self):
        """Unique logical attempt within a pinned authority/account generation.

        The storage adapter must enforce uniqueness on this slot, NOT key().
        Claim, gate, enrollment and witness substitutions must collide in the
        same slot and be rejected by full transcript comparison. Namespace
        and generation must be independently pinned before storage access.
        """
        self.key()
        return _canonical(["alphora.retention-slot.v1", self.identity.authority_id,
                           self.identity.account_digest, self.identity.generation,
                           self.attempt])


def require_enrollment_replay(current, requested):
    """Existing slot only: exact enrollment replay, never a new reservation.

    The adapter must atomically load the unique slot and independently
    retained floor. A missing row cannot be authorized by this predicate.
    """
    if type(current) is not RetentionEnrollment or type(requested) is not RetentionEnrollment:
        raise ValueError("RETENTION_ENROLLMENT")
    if current.storage_slot() != requested.storage_slot():
        raise ValueError("RETENTION_SLOT_MISMATCH")
    if current.key() != requested.key():
        raise ValueError("RETENTION_ENROLLMENT_MISMATCH")
    return current


@dataclass(frozen=True)
class RetentionState:
    enrollment: RetentionEnrollment
    phase: str
    successor: str | None
    terminal: TerminalOutcome | None = None

    def canonical(self):
        if type(self.enrollment) is not RetentionEnrollment:
            raise ValueError("RETENTION_ENROLLMENT")
        self.enrollment.key()
        outcome = self.terminal
        validation = (TerminalOutcome("ABORTED", self.enrollment.claim.expected_digest)
                      if outcome is None else outcome)
        transcript = self.enrollment.transcript(self.phase, self.successor, validation)
        return _canonical(["alphora.retention-state.v1", transcript.hex(),
                           "PENDING" if outcome is None else "TERMINAL"])


def bound_reservation(enrollment):
    """Construct initial intent; NOT permission to create a missing record.

    Only explicit trusted enrollment with atomic create-if-never-enrolled
    may persist this state. A missing record after restoration is ambiguous.
    """
    state = RetentionState(enrollment, "BOUND", None)
    state.canonical()
    return state


def _checked(state):
    if type(state) is not RetentionState:
        raise ValueError("RETENTION_STATE_REQUIRED")
    return state.canonical()


def require_matching_floor(current, retained_floor):
    """Fail on any divergence, including either store being ahead.

    A real implementation must obtain the floor from a separately pinned,
    rollback-resistant witness. This pure comparison is not authentication.
    """
    if _checked(current) != _checked(retained_floor):
        raise ValueError("RETENTION_FLOOR_MISMATCH")


def validate_retention_transition(current, retained_floor, requested):
    """Validate one monotonic transition for an adapter's durable CAS.

    Exact replay returns the current state. Other writes need an actual
    compare-and-swap under a trusted fence; returning a value is not a seal.
    Terminal transitions additionally require positive provider evidence
    and irreversible writer exclusion, which this module cannot establish.
    """
    require_matching_floor(current, retained_floor)
    desired = _checked(requested)
    if current.enrollment.key() != requested.enrollment.key():
        raise ValueError("RETENTION_ENROLLMENT_MISMATCH")
    if current.canonical() == desired:
        return current
    if current.terminal is not None:
        raise ValueError("RETENTION_TERMINAL_IMMUTABLE")
    if requested.terminal is not None:
        if (current.phase != requested.phase
                or current.successor != requested.successor):
            raise ValueError("RETENTION_TERMINAL_PHASE_MISMATCH")
        return requested
    if current.phase == "BOUND" and requested.phase == "PREPARED":
        return requested
    raise ValueError("RETENTION_PREPARE_CONFLICT")


def prepare_retention(current, retained_floor, successor):
    return validate_retention_transition(
        current, retained_floor, replace(current, phase="PREPARED",
                                         successor=successor))


def seal_retention(current, retained_floor, outcome):
    if type(outcome) is not TerminalOutcome:
        raise ValueError("RETENTION_TERMINAL_REQUIRED")
    return validate_retention_transition(
        current, retained_floor, replace(current, terminal=outcome))


def require_prepared_agreement(current, retained_floor, enrollment, journal_successor):
    """Compare an already-durable journal prepare with retained prepare.

    Must be called while fences remain held. Missing/divergent prepare is
    quarantine, not authority to repair one side or commit the provider.
    """
    require_matching_floor(current, retained_floor)
    expected = RetentionState(enrollment, "PREPARED", journal_successor)
    if _checked(current) != _checked(expected):
        raise ValueError("RETENTION_JOURNAL_PREPARE_MISMATCH")
