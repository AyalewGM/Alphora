"""Provider-neutral transaction boundary for the inert #42 authority contract.

No runtime caller, authentication, credentials, challenge issuance or signing.
A trusted independent provider must implement the transaction protocol and
obtain the principal from its verified authentication boundary. A local
fixture is not an independent provider or proof of restore resistance.
"""
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Protocol

from .session_authority_contract import AuthorityStateCandidate
from .session_authority_exchange import AuthorityExchangeRequest
from .session_authority_provider_plan import (
    HistoricalOnly, HistoricalOperation, NewTransitionPlan, ProviderChallenge,
    ProviderEnrollment, _provider_time, plan_cas,
)


class LockedAuthorityTransaction(Protocol):
    """All reads and writes are in one serialized provider-owned transaction.

    Lock enrollment first, then challenge and operation scope, then the
    singleton provider-wide clock row (no subsequent cross-enrollment locks).
    The clock row must serialize all admissions in this provider, not just
    one enrollment. Read trusted time only after locking that row. Even absent
    operation rows must be protected by the enrollment lock and uniqueness.
    The adapter must not suppress exceptions, must roll back on errors, and
    must raise on failed/ambiguous commit. No effect may escape the transaction.
    Store full canonical state and request/receipt bytes without truncation.
    """
    def enrollment(self, scope: str) -> ProviderEnrollment | None: ...
    def challenge(self, scope: str, key: str) -> ProviderChallenge | None: ...
    def operation(self, scope: str, key: str) -> HistoricalOperation | None: ...
    def now(self) -> int: ...
    def clock_floor(self) -> int | None: ...
    def advance_clock_floor(self, expected: int, observed: int) -> int: ...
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


def _observe_provider_time(tx):
    """Advance the singleton provider-wide high-water mark under its lock.

    Provider provisioning must seed a trusted floor before any enrollment.
    Missing or corrupt records fail closed. A co-restored floor is not
    rollback protection; failed/ambiguous commits require external quarantine.
    """
    floor = tx.clock_floor()
    now = tx.now()
    _provider_time(now)
    _provider_time(floor)
    if now < floor:
        raise ValueError("AUTHORITY_PROVIDER_CLOCK_ROLLBACK")
    if now > floor:
        _one_row(tx.advance_clock_floor(floor, now))
        persisted = tx.clock_floor()
        if type(persisted) is not int or persisted != now:
            raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
    return now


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
    rejection = None
    with store.transaction() as tx:
        enrollment = tx.enrollment(scope)
        challenge = tx.challenge(scope, request.challenge)
        prior = tx.operation(scope, request.proposal.operation_id)
        # Do not let an unauthenticated or cross-scope request move the clock.
        if (type(enrollment) is not ProviderEnrollment
                or enrollment.restore_quarantined is not False
                or enrollment.authority_id != request.authority_id
                or enrollment.enrollment_digest != scope
                or enrollment.principal_digest != request.principal_digest
                or enrollment.principal_digest != authenticated_principal_digest
                or enrollment.account_digest != request.proposal.expected.account_digest
                or enrollment.generation != request.proposal.expected.generation):
            raise ValueError("AUTHORITY_PROVIDER_SCOPE_MISMATCH")
        now = _observe_provider_time(tx)
        # A clock-only write must not alter the locked business records.
        # Check before planning, outside the semantic-rejection handler:
        # expiry and historical retry may commit the clock but no other
        # change. A storage mismatch must roll back even on those paths.
        if (tx.enrollment(scope) != enrollment
                or tx.challenge(scope, request.challenge) != challenge
                or tx.operation(scope, request.proposal.operation_id) != prior):
            raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
        # A semantic rejection (including expiry) must not roll back the
        # observed time. Commit only the floor, then report the rejection.
        # Storage failures and uncertain commits still propagate and require
        # provider quarantine/reconciliation; never return an authorization.
        try:
            plan = plan_cas(request, enrollment=enrollment,
                            authenticated_principal_digest=authenticated_principal_digest,
                            challenge=challenge, prior_operation=prior,
                            provider_now=now)
        except ValueError as exc:
            rejection = exc
            plan = None
        if rejection is not None:
            pass
        elif type(plan) is HistoricalOnly:
            result = plan
        elif type(plan) is NewTransitionPlan:
            _one_row(tx.replace_state(scope, request.proposal.expected,
                                      plan.successor))
            _one_row(tx.consume_challenge(scope, plan.consume_challenge))
            _one_row(tx.insert_operation(scope, plan.operation_id,
                                         plan.consume_challenge, plan.record))
            # Row counts alone do not establish durable intent: a faulty
            # trigger/adapter can undo an earlier write while reporting one
            # affected row. Re-read all affected records under the same locks
            # after the final write, before acknowledging a new transition.
            floor = tx.clock_floor()
            if (tx.enrollment(scope) != replace(enrollment, current=plan.successor)
                    or tx.challenge(scope, plan.consume_challenge)
                    != replace(challenge, consumed=True)
                    or tx.operation(scope, plan.operation_id) != plan.record
                    or type(floor) is not int or floor != now):
                raise ValueError("AUTHORITY_PROVIDER_WRITE_MISMATCH")
            result = CommittedOnly(plan.record)
        else:
            raise ValueError("AUTHORITY_PROVIDER_UNKNOWN_PLAN")
    if rejection is not None:
        raise rejection
    if result is None:
        raise ValueError("AUTHORITY_PROVIDER_TRANSACTION_INCOMPLETE")
    return result
