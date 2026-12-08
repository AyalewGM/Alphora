"""Restricted local full-fill evidence, recovered from #127's settlement checks.

Read-only synthetic fixture: no dispatch, settlement, risk admission, or
authenticated venue authority. Call only under the common scoped writer.
"""
from dataclasses import asdict
from decimal import Decimal as D
import json

from ._financial_transaction import FinancialTransactionError
from .broker.bounded_local_replay import BoundedLocalReplay, _encode, _ident, _utc
from .orders import OrderLedger


def _require(condition):
    if not condition:
        raise FinancialTransactionError("LOCAL_FILL_EVIDENCE_MISMATCH")


def _read_local_full_fill_locked(db, ledger, replay, order_id, *,
                                 operation_id, command_json,
                                 expected_enrollment_digest, _allow_settled=False):
    """Bind one persisted synthetic advance receipt to one ACKED ledger order.

    Neither a local digest nor a matching receipt authenticates a real venue.
    Deliberately excludes partial fills, batched fills, and missing ACKs.
    The private settled option verifies a matching ledger fill for recovery. This does not mutate the book or either history.
    """
    _require(type(ledger) is OrderLedger and ledger._db is db
             and type(replay) is BoundedLocalReplay and db.in_transaction
             and all(name == "main" for _, name, _ in
                     db.execute("PRAGMA database_list")))
    replay._require_transaction_binding(db)
    _require(type(expected_enrollment_digest) is str and
             replay._risk_enrollment_digest() == expected_enrollment_digest)
    _ident(order_id)
    _ident(operation_id)
    ledger._verify()
    order = ledger._order_row(order_id)
    _require(((order.status == "ACKED" and order.filled == 0) or
              (_allow_settled and order.status == "FILLED" and order.filled == order.qty))
             and order.mode == "paper" and order.broker_order_id is not None
             and order.side in ("BUY", "SELL"))
    from .broker.bounded_local_replay import MAX_COMMAND
    _require(type(command_json) is str and command_json.isascii()
             and 1 <= len(command_json) <= MAX_COMMAND)
    command = json.loads(command_json)
    _require(_encode(command) == command_json and type(command) is list
             and len(command) == 3 and command[0] == "advance"
             and type(command[1]) is dict and set(command[1]) == {order.symbol})
    at = _utc(command[2])
    # ACK processing can lag an already-incurred venue fill. Preserve the
    # occurrence timestamp; bound it by the verified local SENT event rather
    # than the later ACK. This is local synthetic evidence, not clock trust.
    events = [json.loads(row[0]) for row in db.execute(
        "SELECT canonical FROM order_events WHERE client_order_id=? "
        "ORDER BY sequence", (order.client_order_id,))]
    kinds = ["CREATED", "SENT", "ACKED"]
    if order.status == "FILLED":
        kinds.append("FILL")
    _require([event["kind"] for event in events] == kinds)
    sent_at = _utc(events[1]["occurred_at"])
    _require(order.created_at <= sent_at <= _utc(events[2]["occurred_at"])
             <= order.updated_at and at >= sent_at)
    # Rebuild validates the complete local history and enrollment, including
    # archived events. Read exact operation evidence, never generate a fill.
    venue, _, _, _ = replay._rebuild_with_capacity(db)
    previous = db.execute("SELECT command, receipt FROM " + replay._history_table()
                          + " WHERE operation=?", (operation_id,)).fetchone()
    _require(previous is not None and previous[0] == command_json)
    working = venue.order_by_client(order.client_order_id)
    _require(working is not None and
             (working.broker_order_id, working.client_order_id, working.symbol,
              working.side, working.qty, working.limit_price, working.status,
              working.filled) ==
             (order.broker_order_id, order.client_order_id, order.symbol,
              order.side, order.qty, order.limit_price, "FILLED", order.qty))
    fills = venue.fills(order.broker_order_id)
    _require(len(fills) == 1)
    fill = fills[0]
    _require((fill.broker_order_id, fill.client_order_id, fill.symbol, fill.side,
              fill.qty, fill.occurred_at) ==
             (order.broker_order_id, order.client_order_id, order.symbol,
              order.side, order.qty, at)
             and type(fill.qty) is int and fill.qty > 0
             and type(fill.price) is D and fill.price.is_finite() and fill.price > 0
             and type(fill.fee) is D and fill.fee.is_finite() and fill.fee >= 0
             and working.avg_fill_price == fill.price
             and (fill.price <= order.limit_price if order.side == "BUY"
                  else fill.price >= order.limit_price))
    _ident(fill.fill_id)
    _require(previous[1] == _encode([asdict(fill)]))
    if order.status == "FILLED":
        recorded = db.execute(
            "SELECT fill_id,client_order_id,qty,price,fee,occurred_at "
            "FROM order_fills WHERE client_order_id=?", (order_id,)).fetchall()
        _require(len(recorded) == 1 and
                 (recorded[0][0], recorded[0][1], recorded[0][2],
                  D(recorded[0][3]), D(recorded[0][4]), _utc(recorded[0][5])) ==
                 (fill.fill_id, order_id, fill.qty, fill.price, fill.fee, at))
    return fill


def _post_genesis_buy_fixture(book, ledger, replay, order_id, *,
                              operation_id, command_json,
                              expected_enrollment_digest, now):
    """Post or recover one previously incurred full BUY in a genesis fixture.

    No runtime wiring, new venue execution, partial fills, unrelated orders
    or authenticated authority. New posting still requires a clear, nonhalted
    book. Exact already-settled retrieval is read-only even during a halt or
    reconciliation guard; the original ledger processing timestamp is retained.
    """
    from .reservations import OfflineReservations
    from .orders import _aware
    from ._scoped_financial_transaction import _scoped_financial_write

    _require(type(book) is OfflineReservations and type(ledger) is OrderLedger
             and type(replay) is BoundedLocalReplay and _aware(now))
    db = book._db
    _require(ledger._db is db)
    reads = {"book": book._transaction_rows, "ledger": ledger._transaction_rows,
             "venue": lambda: replay._checkpoint_digest_in_transaction(db)}
    tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                       "hypothetical_sells", "reconciliation_guard"),
              "ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
              "venue": ()}

    def inspect():
        fill = _read_local_full_fill_locked(
            db, ledger, replay, order_id, operation_id=operation_id,
            command_json=command_json,
            expected_enrollment_digest=expected_enrollment_digest,
            _allow_settled=True)
        order = ledger._order_row(order_id)
        state = book._snapshot()
        _require(order.side == "BUY" and book._meta("session_id") == order.session_id
                 and db.execute("SELECT client_order_id FROM orders").fetchall()
                     == [(order_id,)]
                 and not db.execute("SELECT 1 FROM hypothetical_sells").fetchone())
        rows = db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
            "fees_paid,status FROM buy_intents").fetchall()
        _require(len(rows) == 1)
        ident, symbol, qty, limit, stop, budget, filled, paid, status = rows[0]
        _require((ident, symbol, qty, D(limit), D(stop)) ==
                 (order_id, order.symbol, order.qty, order.limit_price,
                  order.stop_price) and D(budget) >= fill.fee)
        postings = db.execute(
            "SELECT id,intent_id,qty,price,fee FROM hypothetical_fills").fetchall()
        if order.status == "ACKED":
            # Keep the new-posting gate; do not apply it to verified read-only
            # retrieval of a receipt already recorded in both components.
            _require(book._guard_state()[0] == "CLEAR" and not state.halted)
            _require((filled, D(paid), status) == (0, D(0), "OPEN")
                     and not postings and not state.positions
                     and now >= order.updated_at and now >= fill.occurred_at)
        else:
            _require((filled, D(paid), status) ==
                     (fill.qty, fill.fee, "FILLED") and len(postings) == 1
                     and (postings[0][0], postings[0][1], postings[0][2],
                          D(postings[0][3]), D(postings[0][4])) ==
                     (fill.fill_id, order_id, fill.qty, fill.price, fill.fee))
        return order, fill

    with _scoped_financial_write(db, reads, tables) as tx:
        order, fill = tx.check(inspect)
        if order.status == "FILLED":
            return order
        tx.apply("book", book._record_checked_buy_fill_locked,
                 order_id, fill.fill_id, fill.qty, fill.price, fee=fill.fee,
                 expected_order=(order.symbol, order.qty, order.limit_price,
                                 order.stop_price))
        result = tx.apply("ledger", ledger._record_fill_locked,
                          order_id, fill.fill_id, fill.qty, fill.price,
                          fee=fill.fee, occurred_at=fill.occurred_at, now=now)
        verified, _ = tx.check(inspect)
        tx.check(_require, verified == result and result.status == "FILLED")
        return result
