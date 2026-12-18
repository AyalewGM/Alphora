"""Restricted current-lifecycle full SELL composition; no runtime authority.

Port the single-position paired settlement contract from #161 to the
current durable lifecycle (#217). Only a previously posted full BUY and
one full liquidation in a trusted common connection are supported.
No partial fills, halt recovery of unposted fills, migration or dispatch.
"""
from decimal import Decimal as D, localcontext

from ._financial_transaction import FinancialTransactionError
from ._financial_connection_policy import verify_financial_connection
from ._scoped_financial_transaction import (
    _ScopedFinancialWrite, _scoped_financial_write,
)
from ._local_fill_evidence import _read_lifecycle_full_fill_locked
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import FillView, OrderLedger, _aware
from .reservations import OfflineReservations


def _require(ok):
    if not ok:
        raise FinancialTransactionError("LOCAL_FULL_SELL_PAIR_MISMATCH")


def _post_local_full_sell(book, ledger, venue, order_id, *,
                          terminal_event_id, expected_session,
                          expected_policy_revision, expected_receipt, now,
                          buy_order_id, buy_terminal_event_id,
                          expected_buy_receipt):
    """Post or read-only replay a full synthetic liquidation after commit."""
    _require(type(book) is OfflineReservations and type(ledger) is OrderLedger
             and type(venue) is _LocalVenueLifecycle
             and type(expected_receipt) is FillView
             and type(expected_buy_receipt) is FillView
             and ledger._db is book._db and venue._db is book._db
             and order_id != buy_order_id and _aware(now))
    db = book._db
    # Require the existing owner connection policy before acquiring a writer.
    # Never silently repair unsafe settings or admit a partially owned database.
    verify_financial_connection(db)
    reads = {"book": book._transaction_rows, "ledger": ledger._transaction_rows,
             "venue": venue.snapshot}
    tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                       "hypothetical_sells", "reconciliation_guard"),
              "ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
              "venue": ()}

    with _scoped_financial_write(db, reads, tables) as tx:
        result, snapshot = _apply_local_full_sell_locked(
            tx, book, ledger, venue, order_id, terminal_event_id=terminal_event_id,
            expected_session=expected_session,
            expected_policy_revision=expected_policy_revision,
            expected_receipt=expected_receipt, now=now,
            buy_order_id=buy_order_id, buy_terminal_event_id=buy_terminal_event_id,
            expected_buy_receipt=expected_buy_receipt)
    return result, snapshot


def _apply_local_full_sell_locked(tx, book, ledger, venue, order_id, *,
                                  terminal_event_id, expected_session,
                                  expected_policy_revision, expected_receipt, now,
                                  buy_order_id, buy_terminal_event_id,
                                  expected_buy_receipt):
    """Provisional full liquidation in an existing trusted common owner.

    The caller owns connection verification, registered scopes and final commit.
    The restricted legacy posting rules and halt veto remain unchanged.
    """
    if type(tx) is not _ScopedFinancialWrite:
        raise FinancialTransactionError("LOCAL_FULL_SELL_PAIR_MISMATCH")
    tx.check(_require, type(book) is OfflineReservations
             and type(ledger) is OrderLedger and type(venue) is _LocalVenueLifecycle
             and type(expected_receipt) is FillView and type(expected_buy_receipt) is FillView
             and ledger._db is book._db and venue._db is book._db
             and tx._guard.db is book._db
             and {"book", "ledger", "venue"} <= tx._tables.keys()
             and order_id != buy_order_id and _aware(now))
    db = book._db

    def inspect():
        buy = _read_lifecycle_full_fill_locked(
            db, ledger, venue, buy_order_id,
            terminal_event_id=buy_terminal_event_id,
            expected_session=expected_session,
            expected_policy_revision=expected_policy_revision)
        sell = _read_lifecycle_full_fill_locked(
            db, ledger, venue, order_id, terminal_event_id=terminal_event_id,
            expected_session=expected_session,
            expected_policy_revision=expected_policy_revision)
        acquired = ledger._order_row(buy_order_id)
        order = ledger._order_row(order_id)
        state = book._snapshot()
        _require(buy == expected_buy_receipt and sell == expected_receipt
                 and acquired.side == "BUY" and acquired.status == "FILLED"
                 and order.side == "SELL" and acquired.symbol == order.symbol
                 and acquired.qty == order.qty
                 and acquired.session_id == order.session_id
                 == book._meta("session_id") == expected_session
                 and acquired.updated_at <= order.created_at
                 and buy.occurred_at <= sell.occurred_at
                 and now >= order.updated_at and now >= sell.occurred_at
                 and buy.fill_id != sell.fill_id
                 and set(db.execute("SELECT client_order_id FROM orders"))
                 == {(buy_order_id,), (order_id,)})
        intents = db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
            "fees_paid,status FROM buy_intents").fetchall()
        _require(len(intents) == 1)
        ident, symbol, qty, limit, stop, budget, filled, paid, status = intents[0]
        _require((ident, symbol, qty, D(limit), D(stop), filled, D(paid), status)
                 == (buy_order_id, acquired.symbol, acquired.qty,
                     acquired.limit_price, acquired.stop_price, buy.qty,
                     buy.fee, "FILLED") and D(budget) >= buy.fee)
        postings = db.execute(
            "SELECT id,intent_id,qty,price,fee FROM hypothetical_fills").fetchall()
        _require(len(postings) == 1 and
                 (postings[0][0], postings[0][1], postings[0][2],
                  D(postings[0][3]), D(postings[0][4]))
                 == (buy.fill_id, buy_order_id, buy.qty, buy.price, buy.fee))
        with localcontext() as context:
            context.prec = 50
            basis = buy.qty * buy.price + buy.fee
        sales = db.execute(
            "SELECT id,sequence,symbol,qty,price,fee,basis_retired "
            "FROM hypothetical_sells").fetchall()
        _require(state.reserved_cash == D(0))
        if order.status == "ACKED":
            _require(book._guard_state()[0] == "CLEAR" and not state.halted
                     and not sales and state.positions == ((symbol, qty, basis),))
        else:
            _require(order.status == "FILLED" and len(sales) == 1
                     and not state.positions and
                     (sales[0][0], sales[0][1], sales[0][2], sales[0][3],
                      D(sales[0][4]), D(sales[0][5]), D(sales[0][6]))
                     == (sell.fill_id, 1, symbol, qty, sell.price, sell.fee, basis))
        return order, state, buy, sell

    order, state, buy, sell = tx.check(inspect)
    if order.status != "FILLED":
        result = tx.apply("ledger", ledger._record_fill_locked, order_id,
                          sell.fill_id, sell.qty, sell.price, fee=sell.fee,
                          occurred_at=sell.occurred_at, now=now)
        snapshot = tx.apply("book", book._record_checked_sell_fill_locked,
                            sell.fill_id, order.symbol, sell.qty,
                            sell.price, fee=sell.fee)
        verified, checked_state, checked_buy, checked_sell = tx.check(inspect)
        tx.check(_require, (verified, checked_state, checked_buy, checked_sell)
                 == (result, snapshot, buy, sell)
                 and result.status == "FILLED")
    else:
        # Exact settled replay is read-only, including a subsequent halt.
        result, snapshot = order, state
    return result, snapshot
