"""Inert provider challenge issuance, not authentication or runtime admission.

The independently authenticated principal and provider-owned store are trusted
adapter inputs. No keys, network, service, signing or enrollment mutation.
A challenge is not authority; only the existing atomic CAS can consume it.
Deployment requires authentication, rate limits and independent restore policy.
"""
from contextlib import AbstractContextManager
import secrets
from typing import Protocol

from .session_authority_contract import AuthorityCASProposal, valid_authority_generation
from .session_authority_provider_plan import ProviderChallenge, ProviderEnrollment, _provider_time
from .session_authority_provider_store import (
    LockedAuthorityTransaction, _observe_provider_time, _one_row,
)
from .session_writer_fence import _digest

# Provider policy, in seconds; caller cannot supply an expiry or nonce.
_CHALLENGE_TTL = 60


class ChallengeIssuanceTransaction(LockedAuthorityTransaction, Protocol):
    def insert_challenge(self, challenge: ProviderChallenge) -> int: ...


class ChallengeIssuanceStore(Protocol):
    def transaction(self) -> AbstractContextManager[ChallengeIssuanceTransaction]: ...


def issue_provider_challenge(store: ChallengeIssuanceStore, *, authority_id,
                             enrollment_digest, authenticated_principal_digest,
                             proposal):
    """Issue for the exact current enrolled predecessor under a provider lock.

    Return only after commit; ambiguity propagates, never returns a grant.
    The adapter must supply the authenticated principal (not a wire field),
    provider clock in epoch seconds, serialization and unique scoped inserts.
    A lost response may leave an unused short-lived challenge; issuance retry
    is not CAS retry. A committed operation must use historical CAS recovery.
    """
    for value in (authority_id, enrollment_digest, authenticated_principal_digest):
        _digest(value)
    if type(proposal) is not AuthorityCASProposal:
        raise ValueError("AUTHORITY_ISSUANCE_PROPOSAL_INVALID")
    digest = proposal.comparison_digest()
    result = None
    with store.transaction() as tx:
        e = tx.enrollment(enrollment_digest)
        if (type(e) is not ProviderEnrollment
                or type(e.restore_quarantined) is not bool
                or e.restore_quarantined
                or not valid_authority_generation(e.generation)):
            raise ValueError("AUTHORITY_ISSUANCE_ENROLLMENT_UNAVAILABLE")
        for value in (e.authority_id, e.enrollment_digest,
                      e.principal_digest, e.account_digest):
            _digest(value)
        if (e.authority_id != authority_id
                or e.enrollment_digest != enrollment_digest
                or e.principal_digest != authenticated_principal_digest
                or e.account_digest != proposal.expected.account_digest
                or e.generation != proposal.expected.generation
                or e.current != proposal.expected):
            raise ValueError("AUTHORITY_ISSUANCE_SCOPE_OR_STATE_MISMATCH")
        if tx.operation(enrollment_digest, proposal.operation_id) is not None:
            raise ValueError("AUTHORITY_ISSUANCE_OPERATION_EXISTS")
        now = _observe_provider_time(tx, enrollment_digest)
        expires = now + _CHALLENGE_TTL
        _provider_time(expires)
        nonce = secrets.token_hex(32)
        _digest(nonce)
        if tx.challenge(enrollment_digest, nonce) is not None:
            raise ValueError("AUTHORITY_ISSUANCE_NONCE_COLLISION")
        result = ProviderChallenge(nonce, enrollment_digest,
                                   authenticated_principal_digest,
                                   e.generation, digest, expires, False)
        _one_row(tx.insert_challenge(result))
    if result is None:
        raise ValueError("AUTHORITY_ISSUANCE_TRANSACTION_INCOMPLETE")
    return result
