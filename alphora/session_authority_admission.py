"""Inert provider-wide admission fence for uncertain provider transactions.

The gate MUST be independently administered and retained outside the provider
restore domain. It is not implemented by this module. No runtime call sites,
authentication, credentials, recovery/reset endpoint or trading authority.

All provider writers must use the same gate, bound by trusted configuration
to the same provider. This wrapper is for already authenticated provider
operations, not a public request handler. Even a rolled-back or invalid
transaction conservatively leaves admission blocked if it exits with an error.
"""
from contextlib import contextmanager
from typing import Protocol

from .session_writer_fence import _digest


class IndependentProviderAdmissionGate(Protocol):
    def begin(self, authority_id: str) -> str:
        """Durably CAS CLEAR to PENDING with a fresh unique ticket.

        Reject missing, corrupt, stale, pending or unavailable state. Return
        only after durable acknowledgement. PENDING excludes ALL admissions
        for this provider across processes/enrollments, even after restart.
        No timeout, lease stealing or automatic release is permitted.
        """
        ...

    def confirm_committed(self, authority_id: str, ticket: str) -> bool:
        """Durably clear only the exact current ticket after known commit.

        Reject stale/foreign tickets, never initialize absent state. A failed
        or ambiguous acknowledgement must not be reported as success.
        Independent recovery and rollback protection are adapter duties.
        """
        ...


class GuardedProviderStore:
    """Wrap provider CAS and issuance transactions with an external veto.

    A crash or exception between begin and known commit leaves the independent
    ticket pending; restoring the inner database cannot clear it. A semantic
    rejection raised *after* successful transaction exit (e.g. expiry or
    capacity) can still preserve the clock floor and finish the ticket.
    The caller must authenticate and scope-check admission before invoking
    this wrapper; no availability guarantee or automatic recovery is offered.
    """

    def __init__(self, store, gate: IndependentProviderAdmissionGate, *,
                 authority_id: str):
        self._authority_id = _digest(authority_id)
        self._store = store
        self._gate = gate

    @contextmanager
    def transaction(self):
        ticket = _digest(self._gate.begin(self._authority_id))
        body_completed = False
        with self._store.transaction() as tx:
            yield tx
            body_completed = True
        # A broken adapter suppressing an exception cannot acknowledge commit.
        if not body_completed:
            raise ValueError("AUTHORITY_ADMISSION_TRANSACTION_INCOMPLETE")
        if self._gate.confirm_committed(self._authority_id, ticket) is not True:
            raise ValueError("AUTHORITY_ADMISSION_CONFIRMATION_FAILED")
