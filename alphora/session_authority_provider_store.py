"""Provider-neutral transaction boundary for the inert #42 authority contract.

No runtime caller, authentication, credentials, challenge issuance or signing.
A trusted independent provider must implement the transaction protocol and
obtain the principal from its verified authentication boundary. A local
fixture is not an independent provider or proof of restore resistance.
"""
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol

from .session_authority_contract import AuthorityStateCandidate
from .session_authority_exchange import AuthorityExchangeRequest
from .session_authority_provider_plan import (
    HistoricalOnly, HistoricalOperation, NewTransitionPlan, ProviderChallenge,
    ProviderEnrollment, plan_cas,
)


class LockedAuthorityTransaction(Protocol):
    """All reads and writes are in one serialized provider-owned transaction.

    Lock enrollment first, then challenge and operation scope; even absent
    operation rows must be protected by the enrollment lock and uniqueness.
    The adapter must not suppress exceptions, must roll back on errors, and
    must raise on failed/ambiguous commit. No effect may escape the transaction.
    Store full canonical state and request/receipt bytes without truncation.
    """
    def enrollment(self, scope: str) -> ProviderEnrollment | None: ...
    def challenge(self, scope: str, key: str) -> ProviderChallenge | None: ...
    def operation(self, scope: str, key: str) -> HistoricalOperation | None: ...
    def now(self) -> int: ...
    def replace_state(self, scope: str, expected: AuthorityStateCandidate,
                      successor: AuthorityStateCandidate) -> int: ...
    def consume_challenge(self, scope: str, key: str) -> int: ...
    def insert_operation(self, scope: str, operation: str, challenge: str,
                         record: HistoricalOperation) -> int: ...


class AuthorityTransactionStore(Protocol):
    def transaction(self) -> AbstractContextManager[LockedAuthorityTransaction]: ...


@dataclass(frozen=True)
class CommittedOnly:
    """New durable receipt input, not authentication or a dispatch permit."""
    record: HistoricalOperation


def _one_row(count):
    if type(count) is not int or count != 1:
        raise ValueError("AUTHORITY_PROVIDER_WRITE_CONFLICT")


def commit_provider_cas(store: AuthorityTransactionStore, request,
                        *, authenticated_principal_digest):
    """Orchestrate one CAS; return only after the provider confirms commit.

    The store and verified principal are trusted-boundary inputs, not wire
    fields. A failed/uncertain commit propagates; the caller must quarantine
    and reconcile with exact historical retry and fresh authenticated read.
    No COMPLETE, settlement release or runtime authorization is provided.
    """
    if type(request) is not AuthorityExchangeRequest:
        raise ValueError("AUTHORITY_EXCHANGE_REQUEST_INVALID")
    request.canonical_bytes()
    scope = request.enrollment_digest
    result = None
    with store.transaction() as tx:
        enrollment = tx.enrollment(scope)
        challenge = tx.challenge(scope, request.challenge)
        prior = tx.operation(scope, request.proposal.operation_id)
        plan = plan_cas(request, enrollment=enrollment,
                        authenticated_principal_digest=authenticated_principal_digest,
                        challenge=challenge, prior_operation=prior,
                        provider_now=tx.now())
        if type(plan) is HistoricalOnly:
            result = plan
        elif type(plan) is NewTransitionPlan:
            _one_row(tx.replace_state(scope, request.proposal.expected,
                                      plan.successor))
            _one_row(tx.consume_challenge(scope, plan.consume_challenge))
            _one_row(tx.insert_operation(scope, plan.operation_id,
                                         plan.consume_challenge, plan.record))
            result = CommittedOnly(plan.record)
        else:
            raise ValueError("AUTHORITY_PROVIDER_UNKNOWN_PLAN")
    if result is None:
        raise ValueError("AUTHORITY_PROVIDER_TRANSACTION_INCOMPLETE")
    return result
