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
                                 expected_enrollment_digest):
    """Bind one persisted synthetic advance receipt to one ACKED ledger order.

    Neither a local digest nor a matching receipt authenticates a real venue.
    Deliberately excludes partial fills, historical settlement retry, batched
    fills, and missing ACKs. This does not mutate the book or either history.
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
    _require(order.status == "ACKED" and order.filled == 0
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
    _require([event["kind"] for event in events] == ["CREATED", "SENT", "ACKED"])
    sent_at = _utc(events[1]["occurred_at"])
    _require(order.created_at <= sent_at <= order.updated_at and at >= sent_at)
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
    return fill
