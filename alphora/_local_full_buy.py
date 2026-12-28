"""Restricted local full-BUY composition; no runtime admission authority.

Reuse the checked ledger/book primitives and scoped owner. Only a trusted,
exclusive common connection and a single synthetic acquisition are supported.
Session/policy pins are caller assertions, not authenticated provenance.
No dispatch, recovery during a halt, migration, SELL or partial fill support.
"""
from decimal import Decimal as D
from types import MethodType

from ._financial_transaction import FinancialTransactionError
from ._financial_connection_policy import verify_financial_connection
from ._scoped_financial_transaction import (
    _ScopedFinancialWrite, _scoped_financial_write,
)
from ._local_fill_evidence import _read_lifecycle_full_fill_locked
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import FillView, OrderLedger, _aware
from .reservations import OfflineReservations


def _paired_buy_state(book, ledger, order_id, session, receipt):
    # Same scoped transaction, validated component snapshots and complete
    # receipt equality for this single-order synthetic fixture.
    ledger._verify()
    state = book._snapshot()
    order = ledger._order_row(receipt.client_order_id)
    def require(ok):
        if not ok:
            raise FinancialTransactionError("SYNTHETIC_BUY_PAIR_MISMATCH")
    require(type(receipt) is FillView and
            order.client_order_id == order_id and order.side == "BUY" and
            order.mode == "paper" and order.broker_order_id is not None and
            order.session_id == ledger.session_id ==
            book._meta("session_id") == session and
            order.status in ("ACKED", "PARTIALLY_FILLED", "FILLED"))
    db = book._db
    require(db.execute("SELECT client_order_id FROM orders").fetchall()
            == [(order_id,)] and
            not db.execute("SELECT 1 FROM hypothetical_sells").fetchone())
    intents = db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,filled,status "
        "FROM buy_intents").fetchall()
    require(len(intents) == 1)
    ident, symbol, qty, limit, stop, filled, status = intents[0]
    require((ident, symbol, qty, D(limit), D(stop), filled, status) ==
            (order_id, order.symbol, order.qty, order.limit_price,
             order.stop_price, order.filled,
             "FILLED" if order.status == "FILLED" else "OPEN"))
    def normalized(rows):
        return {row[0]: (row[1], row[2], D(row[3]), D(row[4]))
                for row in rows}
    ledger_rows = normalized(db.execute(
        "SELECT fill_id,client_order_id,qty,price,fee FROM order_fills"))
    book_rows = normalized(db.execute(
        "SELECT id,intent_id,qty,price,fee FROM hypothetical_fills"))
    require(ledger_rows == book_rows and sum(row[1] for row in ledger_rows.values())
            == order.filled)
    return order, state, ledger_rows



def _local_settlement_scope(book, ledger, venue):
    """Canonical read and write registrations for restricted full settlement."""
    reads = {"book": book._transaction_rows, "ledger": ledger._transaction_rows,
             "venue": venue.snapshot}
    tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                       "hypothetical_sells", "reconciliation_guard"),
              "ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
              "venue": ()}
    return reads, tables


def _has_local_settlement_scope(tx, book, ledger, venue):
    """Check actual registered readers and exact table sets, not just names.

    This remains a trusted Python contract, not protection against a caller
    that mutates private owner state or replaces methods. Extra disjoint
    components (e.g. an eventual cursor) may be registered.
    """
    reads, tables = _local_settlement_scope(book, ledger, venue)
    for name, expected in reads.items():
        actual = tx._registered_snapshots.get(name)
        if (type(actual) is not MethodType or type(expected) is not MethodType
                or actual.__self__ is not expected.__self__
                or actual.__func__ is not expected.__func__
                or tx._tables.get(name) != frozenset(tables[name])):
            return False
    return True


def _post_local_full_buy(book, ledger, venue, order_id, *, terminal_event_id,
                         expected_session, expected_policy_revision,
                         expected_receipt, now):
    """Post or exactly replay one durable synthetic full BUY; return after commit.

    No raw transaction handle escapes. Economics come from durable evidence,
    not the caller. The expected receipt is an additional equality check.
    Existing checked book operations retain their current safety vetoes.
    The supplied observation time must not precede execution or ledger state;
    exact replay does not rewrite the original posting time.
    """
    if (type(book) is not OfflineReservations or type(ledger) is not OrderLedger
            or type(venue) is not _LocalVenueLifecycle
            or type(expected_receipt) is not FillView
            or ledger._db is not book._db or venue._db is not book._db):
        raise FinancialTransactionError("LOCAL_FULL_BUY_COMPONENT_MISMATCH")
    db = book._db
    # Require the existing owner connection policy before acquiring a writer.
    # Never silently repair unsafe settings or admit a partially owned database.
    verify_financial_connection(db)
    reads, tables = _local_settlement_scope(book, ledger, venue)

    with _scoped_financial_write(db, reads, tables) as tx:
        result, state = _apply_local_full_buy_locked(
            tx, book, ledger, venue, order_id, terminal_event_id=terminal_event_id,
            expected_session=expected_session,
            expected_policy_revision=expected_policy_revision,
            expected_receipt=expected_receipt, now=now)
    return result, state


def _apply_local_full_buy_locked(tx, book, ledger, venue, order_id, *,
                                 terminal_event_id, expected_session,
                                 expected_policy_revision, expected_receipt, now):
    """Provisional full BUY inside a trusted, already verified common owner.

    No independent commit, connection setup, admission, or runtime authority.
    The caller owns the complete component scopes, cursor and final commit.
    """
    if type(tx) is not _ScopedFinancialWrite:
        raise FinancialTransactionError("LOCAL_FULL_BUY_COMPONENT_MISMATCH")

    def require(ok):
        if not ok:
            raise FinancialTransactionError("LOCAL_FULL_BUY_PAIR_MISMATCH")

    tx.check(require, type(book) is OfflineReservations
             and type(ledger) is OrderLedger and type(venue) is _LocalVenueLifecycle
             and type(expected_receipt) is FillView
             and ledger._db is book._db and venue._db is book._db
             and tx._guard.db is book._db
             and _has_local_settlement_scope(tx, book, ledger, venue))
    db = book._db
    receipt = tx.check(
        _read_lifecycle_full_fill_locked, db, ledger, venue, order_id,
        terminal_event_id=terminal_event_id, expected_session=expected_session,
        expected_policy_revision=expected_policy_revision)
    tx.check(require, receipt == expected_receipt)
    order, before_state, before = tx.check(_paired_buy_state, book, ledger, order_id,
                                           expected_session, receipt)
    # A caller-supplied observation must not predate the execution or
    # the last durable order update (including late ACK or prior posting).
    # This is a local causal check, not trusted clock/session provenance.
    tx.check(require, _aware(now) and now >= receipt.occurred_at
             and now >= order.updated_at)
    result = tx.apply("ledger", ledger._record_fill_locked, order_id,
                      receipt.fill_id, receipt.qty, receipt.price,
                      fee=receipt.fee, occurred_at=receipt.occurred_at, now=now)
    # Only propagate the actual outer owner fence, never a caller boolean.
    # Ordinary checked BUY and CLEAR settlement retain their existing veto.
    loss_kwargs = {}
    if before_state.halted:
        from ._pinned_loss_incurred import _LossIncurredCommitFence
        if type(tx._commit_fence) is _LossIncurredCommitFence:
            loss_kwargs["_loss_fence"] = tx._commit_fence
    state = tx.apply("book", book._record_checked_buy_fill_locked, order_id,
                     receipt.fill_id, receipt.qty, receipt.price, fee=receipt.fee,
                     expected_order=(order.symbol, order.qty, order.limit_price,
                                     order.stop_price), **loss_kwargs)
    actual, snapshot, after = tx.check(_paired_buy_state, book, ledger,
                                       order_id, expected_session, receipt)
    expected = dict(before)
    expected[receipt.fill_id] = (order_id, receipt.qty, receipt.price, receipt.fee)
    tx.check(require, (actual, snapshot, after) == (result, state, expected)
             and actual.status == "FILLED" and actual.filled == actual.qty)
    verified = tx.check(
        _read_lifecycle_full_fill_locked, db, ledger, venue, order_id,
        terminal_event_id=terminal_event_id, expected_session=expected_session,
        expected_policy_revision=expected_policy_revision)
    tx.check(require, verified == receipt)
    return result, state
