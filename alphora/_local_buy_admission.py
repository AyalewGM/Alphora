"""Restricted fresh local BUY admission under the common financial owner.

No dispatch, replay, protected operation registry, authenticated marks or
runtime permission. A prior intent requires recovery, not new admission.
The caller must separately establish durable loss and protected identity.
"""
from decimal import Decimal as D

from ._financial_transaction import FinancialTransactionError
from ._local_full_buy import _has_local_settlement_scope
from ._scoped_financial_transaction import _ScopedFinancialWrite
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import OrderLedger
from .reservations import OfflineReservations
from .session_equity import SessionEquityCheckpoint


def _require(ok):
    if not ok:
        raise FinancialTransactionError("FRESH_LOCAL_BUY_ADMISSION_MISMATCH")


def _require_existing_open_buy_pairs(db, ledger, venue, session):
    """Restricted unsent BUY history check; not a global recovery authority.

    Only OPEN/CREATED pairs and separately verified FILLED history can be
    considered here. Other BUY lifecycle states require a recovery-aware
    manager and are deliberately refused, not repaired or released.
    """
    ledger._verify()
    orders = {}
    for (ident,) in db.execute(
            "SELECT client_order_id FROM main.orders WHERE side='BUY'"):
        order = ledger._order_row(ident)
        if order.status == "FILLED":
            continue
        _require(order.status == "CREATED" and order.filled == 0
                 and order.broker_order_id is None
                 and order.terminal_reason is None
                 and order.session_id == session and order.mode == "paper")
        orders[ident] = (order.symbol, order.qty, order.limit_price,
                         order.stop_price)
    holds = {}
    for ident, symbol, qty, limit, stop, filled, paid, status in db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,filled,fees_paid,status "
            "FROM main.buy_intents WHERE status != 'FILLED'"):
        _require(status == "OPEN" and filled == 0 and D(paid) == 0)
        holds[ident] = (symbol, qty, D(limit), D(stop))
    _require(holds == orders)
    venue_orders, venue_fills, _ = venue.snapshot()
    _require(not any(row[1] in holds for row in venue_orders)
             and not any(row[2] in holds for row in venue_fills))


def _require_checkpoint_buy_veto(tx, db, session, *, account=None):
    """Refuse new exposure when the same writer sees a persisted LOSS.

    Preserve legacy checkpoint-free component tests. A checkpoint-bearing
    catalog must not be silently treated as a legacy book, even when the
    caller omitted the checkpoint registration. This is a negative veto,
    not authenticated mark provenance or operational admission authority.
    """
    markers = {name for (name,) in db.execute(
        "SELECT name FROM main.sqlite_master WHERE "
        "substr(lower(name),1,15)='session_equity_'")}
    component = "session_checkpoint"
    if not markers:
        _require(component not in tx._registered_snapshots
                 and component not in tx._tables)
        return
    _require({"session_equity_checkpoint", "session_equity_marks",
              "session_equity_genesis", "session_equity_rollovers",
              "session_equity_halt_events"}.issubset(markers)
             and component in tx._registered_snapshots
             and tx._tables.get(component) == frozenset((
                 "session_equity_checkpoint", "session_equity_marks",
                 "session_equity_halt_events")))
    state = SessionEquityCheckpoint(db)._snapshot_in_transaction()
    _require(state.session_id == session and not state.halted)
    # The typed admission must use the very opening and current equity
    # recorded by this checkpoint. A CLEAR checkpoint is not a license
    # to substitute a different (potentially stale) account valuation.
    # This comparison does not authenticate the mark or allow rollover.
    if account is not None:
        _require(account.session_id == state.session_id
                 and account.session_open_equity == state.opening_equity
                 and account.equity == state.last_equity
                 and account.halted is False)


def _apply_fresh_local_buy_admission_locked(
        tx, book, ledger, venue, intent_id, account, proposal, *,
        fee_budget, expected_snapshot, now):
    """Compose a fresh reservation + CREATED, pin final evidence until COMMIT.

    The dedicated admission transaction must end before any lifecycle
    transition. The returned pair is provisional until outer commitment.
    Existing identities, including exact retries, are recovery-only.
    """
    _require(type(tx) is _ScopedFinancialWrite)
    tx.check(_require, type(book) is OfflineReservations
             and type(ledger) is OrderLedger
             and type(venue) is _LocalVenueLifecycle
             and book._db is ledger._db is venue._db is tx._guard.db
             and _has_local_settlement_scope(tx, book, ledger, venue))
    db = book._db

    def hold():
        return db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,"
            "filled,fees_paid,status FROM main.buy_intents WHERE id=?",
            (intent_id,)).fetchone()

    def no_venue_identity():
        return not any(db.execute(
            "SELECT 1 FROM main." + table + " WHERE client_order_id=?",
            (intent_id,)).fetchone() for table in
            ("local_venue_order_v1", "local_venue_fill_v1"))

    def fresh():
        _require(hold() is None and not db.execute(
            "SELECT 1 FROM main.orders WHERE client_order_id=?",
            (intent_id,)).fetchone() and no_venue_identity())
        _require(book._snapshot() == expected_snapshot
                 and not expected_snapshot.halted
                 and expected_snapshot.session_id == ledger.session_id
                 == account.session_id)
    tx.check(fresh)
    tx.check(_require_checkpoint_buy_veto, tx, db, expected_snapshot.session_id,
             account=account)
    tx.check(_require_existing_open_buy_pairs, db, ledger, venue,
             expected_snapshot.session_id)
    venue_before = tx.check(venue.snapshot)
    reserved = tx.apply("book", book._reserve_checked_buy_locked,
                        intent_id, account, proposal, fee_budget=fee_budget,
                        expected_snapshot=expected_snapshot)
    created = tx.apply("ledger", ledger._create_locked, intent_id,
                       symbol=proposal.symbol, side="BUY",
                       qty=int(proposal.quantity), limit_price=proposal.price,
                       stop_price=proposal.stop_price, now=now)
    expected_hold = (intent_id, proposal.symbol, int(proposal.quantity),
                     proposal.price, proposal.stop_price, fee_budget,
                     0, D(0), "OPEN")
    session = expected_snapshot.session_id

    # Both checked primitives verified their exact permitted deltas. Pin the
    # full resulting state, not just the new pair or aggregate exposure.
    # This dedicated transaction permits no further DML, including a write
    # that is subsequently restored to the same rows.
    book_after = tx.check(book._transaction_rows)
    ledger_after = tx.check(ledger._transaction_rows)
    changes_after = db.total_changes

    def final_pair():
        _require_checkpoint_buy_veto(tx, db, session, account=account)
        _require(db.total_changes == changes_after
                 and book._transaction_rows() == book_after
                 and ledger._transaction_rows() == ledger_after)
        row = hold()
        _require(row is not None)
        _require((row[0], row[1], row[2], D(row[3]), D(row[4]), D(row[5]),
                  row[6], D(row[7]), row[8]) == expected_hold)
        actual = ledger._order_row(intent_id)
        _require(actual == created and
                 (actual.client_order_id, actual.symbol, actual.side, actual.qty,
                  actual.limit_price, actual.stop_price, actual.status,
                  actual.filled, actual.session_id, actual.mode,
                  actual.broker_order_id, actual.terminal_reason) ==
                 (intent_id, expected_hold[1], "BUY", expected_hold[2],
                  expected_hold[3], expected_hold[4], "CREATED", 0, session,
                  "paper", None, None))
        _require(book._snapshot() == reserved and not reserved.halted
                 and reserved.session_id == book._meta("session_id")
                 == ledger.session_id == session
                 and venue.snapshot() == venue_before and no_venue_identity())

    tx.require_at_commit(final_pair)
    return created, reserved
