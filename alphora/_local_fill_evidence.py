"""Restricted read-only synthetic full-fill evidence on the current lifecycle.

Port the receipt-binding pattern from #159/#161, not the obsolete replay
adapter. Call only under a trusted common writer with verified schema and
session/policy provenance. No dispatch, posting, admission, or recovery
authority; a mismatch must be handled by the caller, never erase evidence.
"""
from datetime import datetime
from decimal import Decimal as D
import json

from ._financial_transaction import FinancialTransactionError
from .broker._local_venue_events import _LocalOrderBinding, _ident, _instant, _money
from .broker._local_venue_lifecycle import _LocalVenueLifecycle, _full_fill_digest
from .orders import FillView, OrderLedger


def _require(ok):
    if not ok:
        raise FinancialTransactionError("LOCAL_FULL_FILL_EVIDENCE_MISMATCH")


def _read_lifecycle_full_fill_locked(db, ledger, venue, order_id, *,
                                     terminal_event_id, expected_session,
                                     expected_policy_revision):
    """Return a persisted full fill, bound to an ACKED or exactly FILLED order.

    Partial/batched fills and cancellation races are excluded. Expected
    session/policy are caller pins, not independently authenticated identity.
    The caller must still require paired book settlement before commit.
    """
    _require(type(ledger) is OrderLedger and ledger._db is db
             and type(venue) is _LocalVenueLifecycle and venue._db is db
             and db.in_transaction and all(name == "main" for _, name, _
                                           in db.execute("PRAGMA database_list")))
    _ident(order_id)
    _ident(terminal_event_id)
    _ident(expected_session)
    _ident(expected_policy_revision)
    ledger._verify()
    order = ledger._order_row(order_id)
    _require(order.mode == "paper" and order.session_id == expected_session
             and ledger.session_id == expected_session
             and order.broker_order_id is not None
             and ((order.status == "ACKED" and order.filled == 0)
                  or (order.status == "FILLED" and order.filled == order.qty)))
    binding = _LocalOrderBinding(order.broker_order_id, order_id,
                                 expected_session, expected_policy_revision,
                                 order.symbol, order.side, order.qty,
                                 order.limit_price)
    orders, fills, events = venue.snapshot()
    # A matching order-local receipt is not sufficient when the shared
    # venue lifecycle has a missing or displaced sequence. This validates
    # observed continuity only, not authenticity or a rolled-back suffix.
    _require(all(type(row[0]) is int and row[0] == expected
                 for expected, row in enumerate(events, 1)))
    _require([row for row in orders if row[0] == order.broker_order_id
              or row[1] == order_id] == [binding.row()])
    lifecycle = [row for row in events if row[2] == order.broker_order_id]
    _require(len(lifecycle) == 2)
    accepted, terminal = lifecycle
    _require(len(accepted) == len(terminal) == 7)
    _require(accepted[3] == "ACCEPTED" and accepted[5] is None
             and accepted[6] is None
             and order.broker_order_id == f"paper-{accepted[0]:08d}"
             and terminal[3] == "FILLED" and terminal[1] == terminal_event_id
             and terminal[0] > accepted[0] and terminal[5] is not None)
    raw = [row for row in fills if row[1] == order.broker_order_id
           or row[2] == order_id or row[0] == terminal[5]]
    _require(len(raw) == 1)
    row = raw[0]
    _require(terminal[6] == _full_fill_digest(row))
    fill_id, broker_id, client_id, session, policy, symbol, side, qty, price, fee, at, version = row
    price, fee = D(price), D(fee)
    stamp = datetime.fromisoformat(at)
    accepted_at = datetime.fromisoformat(accepted[4])
    _require((fill_id, broker_id, client_id, session, policy, symbol, side, qty, version)
             == (terminal[5], order.broker_order_id, order_id, expected_session,
                 expected_policy_revision, order.symbol, order.side, order.qty, 1)
             and type(qty) is int and _ident(fill_id) == fill_id
             and _money(price, positive=True) == row[8]
             and _money(fee) == row[9]
             and _instant(stamp) == at == terminal[4]
             and _instant(accepted_at) == accepted[4]
             and accepted_at <= stamp
             and (price <= order.limit_price if side == "BUY"
                  else price >= order.limit_price))
    journal = [json.loads(record[0]) for record in db.execute(
        "SELECT canonical FROM order_events WHERE client_order_id=? ORDER BY sequence",
        (order_id,))]
    kinds = ["CREATED", "SENT", "ACKED"]
    if order.status == "FILLED":
        kinds.append("FILL")
    _require([record["kind"] for record in journal] == kinds)
    sent_at = datetime.fromisoformat(journal[1]["occurred_at"])
    ack_at = datetime.fromisoformat(journal[2]["occurred_at"])
    # ACK is an observation of venue acceptance, not an event that can
    # precede acceptance. It may legitimately arrive after execution.
    _require(order.created_at <= sent_at <= accepted_at <= ack_at)
    recorded = db.execute(
        "SELECT fill_id,client_order_id,qty,price,fee,occurred_at "
        "FROM order_fills WHERE client_order_id=?", (order_id,)).fetchall()
    if order.status == "FILLED":
        _require(len(recorded) == 1)
        old = recorded[0]
        _require((old[0], old[1], old[2], D(old[3]), D(old[4]),
                  datetime.fromisoformat(old[5])) ==
                 (fill_id, order_id, qty, price, fee, stamp))
    else:
        _require(not recorded)
    return FillView(fill_id, order_id, qty, price, fee, stamp)
