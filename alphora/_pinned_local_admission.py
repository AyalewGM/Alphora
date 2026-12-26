"""Restricted first local BUY composition for an independently pinned owner.

No runtime enrollment, authentication provider, market data, dispatch, or
recovery. A trusted operator must supply all independent pins, including
the exact staged successor and capacity envelope. Never use request-derived
pins or fall back to legacy writers on failure. Only pristine, default-policy,
single-session stores are supported; results are accounting evidence only.
"""
from decimal import Decimal as D

from ._financial_capacity_reservation import (
    _append_capacity_reservation_locked, _capacity_request_digest,
)
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_finalization import _finalize_committed_operation
from ._financial_operation_registry import (
    _StagedCommitFence, _digest, _observe_after_pinned_prearm, _stage_expected,
)
from ._financial_preflight import (
    _reference_financial_catalog, _require_provisional_checkpoint_genesis,
    _verified_settled_financial_write,
)
from ._local_buy_admission import _apply_fresh_local_buy_admission_locked
from ._local_full_buy import _local_settlement_scope
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import OrderLedger
from .reservations import OfflineReservations
from .risk import BuyProposal, PaperAccount, DEFAULT_RISK_POLICY, INITIAL_EQUITY
from .session_equity import SessionEquityState

_ERROR = "PINNED_FIRST_ADMISSION_UNVERIFIED"


def _admit_pinned_first_buy(registry, *, expected_row, expected_catalog,
                           operation, expected, trusted_request_digest,
                           checkpoint_pin, venue_config, reservation,
                           proposal, fee_budget, now, observe=None,
                           observation_deadline_ns=None, loss_token=None):
    """Bind existing owner primitives without exposing a writer or dispatch.

    Publish independent PENDING before opening the financial store; construct
    book, ledger and venue on the same enrolled connection. The receipt and
    reservation precede the typed pair. Return only after finalization and
    never retry on exception: commitment may have occurred. Even successful
    finalization is not permission to dispatch. The independently authenticated
    evidence source and operational integration remain separate requirements.
    The restricted owner must supply a trusted synchronous observer. Its
    response must echo the exact scope and explicitly report CLEAR or LOSS.
    Matching scope is not authentication; never expose this interface to
    request-selected callbacks, and never treat its result as dispatch authority.
    """
    if (type(expected_row) is not tuple or len(expected_row) != 14
            or type(expected_row[9]) is not int or expected_row[9] != 0
            or type(checkpoint_pin) is not tuple or len(checkpoint_pin) != 2
            or type(checkpoint_pin[0]) is not SessionEquityState
            or type(reservation) is not dict or type(proposal) is not BuyProposal):
        raise ValueError(_ERROR)
    reservation = reservation.copy()
    state = checkpoint_pin[0]
    session = state.session_id
    policy = reservation.get("policy")
    if (type(reservation.get("revision")) is not int
            or reservation["revision"] != 0 or reservation.get("session") != session
            or reservation.get("shares") != proposal.quantity
            or state.revision != 0 or state.halted
            or state.opening_equity != INITIAL_EQUITY
            or state.last_equity != INITIAL_EQUITY):
        raise ValueError(_ERROR)
    if expected_catalog != _reference_financial_catalog(
            session_id=session, venue_config=venue_config,
            checkpoint_opening_receipt=state.opening_receipt,
            receipt_bearing=True, capacity_bearing=True):
        raise ValueError(_ERROR)
    if _digest(expected) == _digest(expected_row[10]):
        raise ValueError(_ERROR)
    identity = dict(portfolio=expected_row[1], authority=expected_row[2],
                    epoch=expected_row[4], prior=expected_row[10],
                    operation=operation)
    if _capacity_request_digest(**identity, **reservation) != _digest(trusted_request_digest):
        raise ValueError(_ERROR)
    # Retain the original independent enrollment across the unlocked gaps.
    # Never adopt a replacement authority/store pin from a later registry read.
    enrollment = expected_row[:5] + expected_row[6:9]
    if not callable(observe) or observation_deadline_ns is None or loss_token is None:
        raise ValueError(_ERROR)
    # Bind the observation to the original independent enrollment, predecessor,
    # request, session, policy, mark cut and deadline, not merely CLEAR state.
    scope = (expected_row, operation, trusted_request_digest, session, policy,
             checkpoint_pin, observation_deadline_ns)

    def observe_scope():
        response = observe(scope)
        if (type(response) is not tuple or len(response) != 2
                or response[0] != scope or type(response[1]) is not bool):
            return None
        return response[1]

    _observe_after_pinned_prearm(
        registry, expected_row=expected_row, expected_catalog=expected_catalog,
        operation=operation, loss_token=loss_token, observe=observe_scope,
        deadline_ns=observation_deadline_ns)
    op = dict(**identity, store=expected_row[6], revision=0)
    _stage_expected(registry, **op, expected=expected,
                    expected_enrollment=enrollment)
    fence = _StagedCommitFence(registry, **op, expected=expected,
                               expected_catalog=expected_catalog,
                               trusted_request_digest=trusted_request_digest,
                               expected_enrollment=enrollment,
                               observation_deadline_ns=observation_deadline_ns)
    with _open_enrolled_financial_connection(
            expected_row[6], device=expected_row[7], inode=expected_row[8]) as db:
        # A deadline-bearing admission must not wait in SQLite's busy handler
        # after its final freshness check. Configure this exclusively owned
        # connection before SQL scope/BEGIN; a busy COMMIT is uncertainty and
        # the consumed registry attempt remains quarantined. This does not
        # bound OS scheduling, storage latency, or authenticate the clock.
        db.execute("PRAGMA busy_timeout=0")
        if db.execute("PRAGMA busy_timeout").fetchone() != (0,):
            raise ValueError(_ERROR)
        # No legacy constructor, independent commit, or raw writer escapes.
        book = OfflineReservations.__new__(OfflineReservations)
        book._db = db
        book._policy = DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db = db
        ledger._session = session
        venue = _LocalVenueLifecycle(db)
        reads, tables = _local_settlement_scope(book, ledger, venue)
        with _verified_settled_financial_write(
                db, reads, tables, session_id=session, venue_config=venue_config,
                settled_policy_revision=policy, checkpoint_pin=checkpoint_pin,
                commit_fence=fence,
                capacity_admission_pins=((), ((1, trusted_request_digest),))) as tx:
            tx.check(_require_provisional_checkpoint_genesis, db,
                     session_id=session, opening_receipt=state.opening_receipt)
            snapshot = tx.check(book._snapshot)
            if (snapshot.cash != INITIAL_EQUITY or snapshot.reserved_cash
                    or snapshot.positions or snapshot.pending or snapshot.halted
                    or snapshot.realized_pnl):
                raise ValueError(_ERROR)
            # Do not accept caller-inflated equity for the first admission.
            account = PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                                   INITIAL_EQUITY, D(0), session)
            tx.apply("capacity_reservation", _append_capacity_reservation_locked,
                     db, expected_catalog, trusted_request_digest=trusted_request_digest,
                     **reservation)
            created, reserved = _apply_fresh_local_buy_admission_locked(
                tx, book, ledger, venue, reservation["order"], account, proposal,
                fee_budget=fee_budget, expected_snapshot=snapshot, now=now)
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest, expected_enrollment=enrollment)
    return created, reserved, final


def _recover_pinned_first_buy(registry, *, expected_row, expected_catalog,
                              operation, expected, trusted_request_digest,
                              required_loss):
    """Finalize an interrupted first admission without re-running admission.

    All pins, including the original prearm row and explicit LOSS witness
    (None means no asserted witness), must come from the same independent
    operator evidence used for admission, never from either candidate DB.
    Only the exact committed successor or its current-revision finalized
    replay can succeed. No financial DML, dispatch, fresh admission, or
    retry of an uncertain write. This is restricted accounting recovery,
    not runtime authentication or resistance to external registry rollback.
    """
    if (type(expected_row) is not tuple or len(expected_row) != 14
            or type(expected_row[0]) is not int or expected_row[0] != 1
            or type(expected_row[9]) is not int or expected_row[9] != 0
            or expected_row[5] is not None
            or expected_row[11:] != (None, None, 0)
            or expected_catalog is None
            or _digest(expected) == _digest(expected_row[10])):
        raise ValueError(_ERROR)
    return _finalize_committed_operation(
        registry, portfolio=expected_row[1], authority=expected_row[2],
        epoch=expected_row[4], store=expected_row[6], revision=0,
        prior=expected_row[10], operation=operation, expected=expected,
        expected_catalog=expected_catalog,
        request_digest=_digest(trusted_request_digest),
        expected_enrollment=expected_row[:5] + expected_row[6:9],
        required_loss=required_loss)
