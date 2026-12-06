"""Inert provider challenge issuance, not authentication or runtime admission.

The independently authenticated principal and provider-owned store are trusted
adapter inputs. No keys, network, service, signing or enrollment mutation.
A challenge is not authority; only the existing atomic CAS can consume it.
Deployment requires authentication, operational abuse limits and independent restore policy.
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
# Inert reference policy only: bound outstanding and retained rows. Never
# delete challenge history here: historical CAS requires the consumed row.
# Capacity exhaustion stops issuance until an independently reviewed recovery
# or archival policy exists; it must not silently reset the quota.
_MAX_ACTIVE_PER_ENROLLMENT = 16
_MAX_RETAINED_PER_ENROLLMENT = 4096
_MAX_RETAINED_PROVIDER = 65536


class ChallengeIssuanceTransaction(LockedAuthorityTransaction, Protocol):
    def challenge_counts(self, scope: str, observed: int) -> tuple[int, int, int]:
        """Return active scoped, all scoped, all provider rows respectively.

        Read under the already-locked singleton clock row, including rows
        from other enrollments in the provider total. All issuance writers
        must honor that lock. Active means unconsumed and expiry > observed;
        retained counts include expired and consumed rows. Never truncate.
        """
        ...
    def retained_history_digest(self, *, exclude_challenge: tuple[str, str] | None = None) -> str:
        """Digest all retained challenge and operation rows, all fields.

        Use deterministic, unambiguous serialization and a collision-resistant
        digest. Read under the singleton clock lock without acquiring any
        cross-enrollment locks. Exclude only the exact newly issued scoped
        challenge when verifying insertion; never exclude operation rows.
        All provider writers must honor the clock lock. This is an integrity
        postcondition, not protection against a dishonest adapter or restore.
        """
        ...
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
    capacity_rejected = False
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
        # Acquire the existing clock lock before taking the baseline, in
        # the documented enrollment -> scope -> clock order. Expiry may
        # change active counts, but cannot change any retained row.
        _provider_time(tx.clock_floor())
        history = _digest(tx.retained_history_digest())
        now = _observe_provider_time(tx)
        if _digest(tx.retained_history_digest()) != history:
            raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
        # A clock write must not change the locked enrollment or create an
        # operation for this proposal. Check even on capacity denial.
        if (tx.enrollment(enrollment_digest) != e
                or tx.operation(enrollment_digest, proposal.operation_id) is not None):
            raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
        expires = now + _CHALLENGE_TTL
        _provider_time(expires)
        counts = tx.challenge_counts(enrollment_digest, now)
        if (type(counts) is not tuple or len(counts) != 3
                or any(type(n) is not int or n < 0 for n in counts)
                or not counts[0] <= counts[1] <= counts[2]):
            raise ValueError("AUTHORITY_ISSUANCE_COUNTS_INVALID")
        active, retained, total = counts
        if (active >= _MAX_ACTIVE_PER_ENROLLMENT
                or retained >= _MAX_RETAINED_PER_ENROLLMENT
                or total >= _MAX_RETAINED_PROVIDER):
            # Commit the observed clock floor even on capacity denial.
            capacity_rejected = True
        else:
            nonce = secrets.token_hex(32)
            _digest(nonce)
            if tx.challenge(enrollment_digest, nonce) is not None:
                raise ValueError("AUTHORITY_ISSUANCE_NONCE_COLLISION")
            result = ProviderChallenge(nonce, enrollment_digest,
                                       authenticated_principal_digest,
                                       e.generation, digest, expires, False)
            _one_row(tx.insert_challenge(result))
            # An affected row count is not a durable receipt. A faulty
            # trigger or adapter can alter/delete the issued challenge or
            # disturb the predecessor, clock or retained row counts.
            persisted_floor = tx.clock_floor()
            persisted_counts = tx.challenge_counts(enrollment_digest, now)
            if (tx.challenge(enrollment_digest, nonce) != result
                    or tx.enrollment(enrollment_digest) != e
                    or tx.operation(enrollment_digest, proposal.operation_id) is not None
                    or type(persisted_floor) is not int or persisted_floor != now
                    or type(persisted_counts) is not tuple
                    or any(type(n) is not int for n in persisted_counts)
                    or persisted_counts != (active + 1, retained + 1, total + 1)
                    or _digest(tx.retained_history_digest(
                        exclude_challenge=(enrollment_digest, nonce))) != history):
                raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
    if capacity_rejected:
        raise ValueError("AUTHORITY_ISSUANCE_CAPACITY")
    if result is None:
        raise ValueError("AUTHORITY_ISSUANCE_TRANSACTION_INCOMPLETE")
    return result
