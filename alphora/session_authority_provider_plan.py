"""Provider-side CAS transaction planning contract for #42 (inert).

Inputs must come from independently authenticated, externally enrolled and
locked provider records, never the request's asserted principal or local DB.
No authentication, storage, challenge issuance, signing or runtime admission
is implemented here. An adapter must lock enrollment/challenge/operation
rows, call this planner, and atomically persist all new effects before
returning any receipt; a historical receipt is never a dispatch permit.
"""
from dataclasses import dataclass

from .session_authority_contract import (
    AuthorityStateCandidate, valid_authority_generation,
)
from .session_authority_exchange import (
    AuthorityExchangeRequest, committed_receipt_bytes,
)
from .session_writer_fence import _digest


@dataclass(frozen=True)
class ProviderEnrollment:
    authority_id: str
    enrollment_digest: str
    principal_digest: str
    account_digest: str
    generation: int
    current: AuthorityStateCandidate
    restore_quarantined: bool


@dataclass(frozen=True)
class ProviderChallenge:
    challenge: str
    enrollment_digest: str
    principal_digest: str
    generation: int
    proposal_digest: str
    expires_at: int
    consumed: bool


@dataclass(frozen=True)
class HistoricalOperation:
    request_bytes: bytes
    receipt_bytes: bytes


@dataclass(frozen=True)
class NewTransitionPlan:
    successor: AuthorityStateCandidate
    consume_challenge: str
    operation_id: str
    record: HistoricalOperation


@dataclass(frozen=True)
class HistoricalOnly:
    record: HistoricalOperation


def _provider_time(value):
    if type(value) is not int or not 0 <= value <= (1 << 63) - 1:
        raise ValueError("AUTHORITY_PROVIDER_TIME_INVALID")


def plan_cas(request, *, enrollment, authenticated_principal_digest,
             challenge, prior_operation, provider_now):
    """Plan under provider-owned locks; this function never commits anything.

    The adapter must get authenticated_principal_digest from a verified
    authentication boundary, not a caller-controlled field. Missing provider
    records, expired challenges, restore incidents, or conflicts reject.
    A prior operation is loaded by the enrolled scope and exact operation ID.
    Exact retry is historical only and cannot bypass restore quarantine.
    """
    if (type(request) is not AuthorityExchangeRequest
            or type(enrollment) is not ProviderEnrollment):
        raise ValueError("AUTHORITY_PROVIDER_ENROLLMENT_REQUIRED")
    raw = request.canonical_bytes()
    for value in (enrollment.authority_id, enrollment.enrollment_digest,
                  enrollment.principal_digest, enrollment.account_digest,
                  authenticated_principal_digest):
        _digest(value)
    if (not valid_authority_generation(enrollment.generation)
            or type(enrollment.current) is not AuthorityStateCandidate
            or type(enrollment.restore_quarantined) is not bool
            or enrollment.restore_quarantined):
        raise ValueError("AUTHORITY_PROVIDER_ENROLLMENT_UNAVAILABLE")
    enrollment.current.validate_history()
    expected = request.proposal.expected
    if (request.authority_id != enrollment.authority_id
            or request.enrollment_digest != enrollment.enrollment_digest
            or request.principal_digest != enrollment.principal_digest
            or authenticated_principal_digest != enrollment.principal_digest
            or expected.account_digest != enrollment.account_digest
            or expected.generation != enrollment.generation
            or enrollment.current.account_digest != enrollment.account_digest
            or enrollment.current.generation != enrollment.generation
            or enrollment.current.genesis != expected.genesis):
        raise ValueError("AUTHORITY_PROVIDER_SCOPE_MISMATCH")
    _provider_time(provider_now)
    if type(challenge) is not ProviderChallenge:
        raise ValueError("AUTHORITY_PROVIDER_CHALLENGE_REQUIRED")
    for value in (challenge.challenge, challenge.enrollment_digest,
                  challenge.principal_digest, challenge.proposal_digest):
        _digest(value)
    _provider_time(challenge.expires_at)
    if (not valid_authority_generation(challenge.generation)
            or type(challenge.consumed) is not bool
            or challenge.challenge != request.challenge
            or challenge.enrollment_digest != enrollment.enrollment_digest
            or challenge.principal_digest != authenticated_principal_digest
            or challenge.generation != enrollment.generation
            or challenge.proposal_digest != request.proposal.comparison_digest()):
        raise ValueError("AUTHORITY_PROVIDER_CHALLENGE_SCOPE_MISMATCH")
    receipt = committed_receipt_bytes(request)
    if prior_operation is not None:
        if (type(prior_operation) is not HistoricalOperation
                or type(prior_operation.request_bytes) is not bytes
                or type(prior_operation.receipt_bytes) is not bytes
                or prior_operation.request_bytes != raw
                or prior_operation.receipt_bytes != receipt
                or not challenge.consumed):
            raise ValueError("AUTHORITY_PROVIDER_OPERATION_CONFLICT")
        # A historical operation cannot be ahead of the retained provider
        # state. The supported one-claim history also retains the same claim.
        successor = request.proposal.successor
        current = enrollment.current
        if (current.sequence < successor.sequence
                or (successor.pending is not None
                    and current.pending != successor.pending)
                or (successor.draining and not current.draining)
                or (current.sequence == successor.sequence
                    and current != successor)):
            raise ValueError("AUTHORITY_PROVIDER_HISTORY_MISMATCH")
        return HistoricalOnly(prior_operation)
    if challenge.consumed or provider_now >= challenge.expires_at:
        raise ValueError("AUTHORITY_PROVIDER_CHALLENGE_UNAVAILABLE")
    if enrollment.current != expected:
        raise ValueError("AUTHORITY_PROVIDER_PREDECESSOR_MISMATCH")
    return NewTransitionPlan(request.proposal.successor, request.challenge,
                             request.proposal.operation_id,
                             HistoricalOperation(raw, receipt))
