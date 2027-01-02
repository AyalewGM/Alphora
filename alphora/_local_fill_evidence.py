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
    return _read_verified_order_full_fill_locked(
        db, venue, order, terminal_event_id=terminal_event_id,
        expected_session=expected_session,
        expected_policy_revision=expected_policy_revision)


def _read_verified_order_full_fill_locked(db, venue, order, *, terminal_event_id,
                                          expected_session, expected_policy_revision):
    """Shared receipt comparison, not a ledger or history verifier.

    Call only after the appropriate legacy or V3 ledger replay has succeeded.
    The origin pair must come from the enclosing verified history.
    """
    _require(db.in_transaction and type(venue) is _LocalVenueLifecycle
             and venue._db is db and order.session_id == expected_session
             and order.mode == "paper" and order.broker_order_id is not None
             and ((order.status == "ACKED" and order.filled == 0)
                  or (order.status == "FILLED" and order.filled == order.qty)))
    order_id = order.client_order_id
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


def _require_posted_full_fill_concordance_locked(
        db, ledger, venue, *, expected_session, expected_policy_revision):
    """Check all observed full-fill receipts in one common-store snapshot.

    This is a read-only readiness prerequisite, not an admission or recovery
    decision. Pending orders, partial fills, trusted history continuity and
    protected operation finalization remain separate requirements. Never
    repair a missing receipt or infer settlement from aggregate balances.
    """
    _require(type(ledger) is OrderLedger and ledger._db is db
             and type(venue) is _LocalVenueLifecycle and venue._db is db
             and db.in_transaction and all(name == "main" for _, name, _
                                           in db.execute("PRAGMA database_list")))
    _ident(expected_session)
    _ident(expected_policy_revision)
    ledger._verify()
    _, fills, events = venue.snapshot()
    _require(all(type(row[0]) is int and row[0] == expected
                 for expected, row in enumerate(events, 1)))
    terminal = {row[5]: row[1] for row in events if row[3] == "FILLED"}
    _require(len(terminal) == sum(row[3] == "FILLED" for row in events)
             and set(terminal) == {row[0] for row in fills})
    ledger_ids = {row[0] for row in db.execute(
        "SELECT fill_id FROM main.order_fills")}
    _require(ledger_ids == set(terminal))
    expected_buys, expected_sells, expected_buy_intents = {}, {}, {}
    _require(db.execute("SELECT value FROM main.book_meta WHERE key='session_id'").fetchall()
             == [(expected_session,)])
    for row in fills:
        receipt = _read_lifecycle_full_fill_locked(
            db, ledger, venue, row[2], terminal_event_id=terminal[row[0]],
            expected_session=expected_session,
            expected_policy_revision=expected_policy_revision)
        order = ledger._order_row(receipt.client_order_id)
        _require(order.status == "FILLED")
        economics = (receipt.qty, receipt.price, receipt.fee)
        if order.side == "BUY":
            expected_buys[receipt.fill_id] = (receipt.client_order_id,) + economics
            expected_buy_intents[receipt.client_order_id] = (
                order.symbol, order.qty, order.limit_price, order.stop_price,
                order.filled, "FILLED")
        else:
            _require(order.side == "SELL")
            # The legacy book's SELL receipt stores symbol, not order/time;
            # those fields are checked by the canonical ledger/venue reader.
            expected_sells[receipt.fill_id] = (order.symbol,) + economics
    actual_buys = {ident: (intent, qty, D(price), D(fee))
                   for ident, intent, qty, price, fee in db.execute(
                       "SELECT id,intent_id,qty,price,fee FROM main.hypothetical_fills")}
    actual_sells = {ident: (symbol, qty, D(price), D(fee))
                    for ident, symbol, qty, price, fee in db.execute(
                        "SELECT id,symbol,qty,price,fee FROM main.hypothetical_sells")}
    _require(actual_buys == expected_buys and actual_sells == expected_sells)
    # Receipts alone do not bind holdings to the correct instrument or
    # reservation terms. Match every filled BUY intent to the canonical
    # ledger/venue order; OPEN or CANCELLED intents require separate admission
    # checks and cannot substitute for a filled intent.
    actual_buy_intents = {
        ident: (symbol, qty, D(limit), D(stop), filled, status)
        for ident, symbol, qty, limit, stop, filled, status in db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,filled,status "
            "FROM main.buy_intents WHERE status='FILLED'")}
    _require(actual_buy_intents == expected_buy_intents)
    # The legacy book replays SELL cost basis in its local sequence. A
    # matching receipt map alone does not establish this sequence: cent
    # rounding can change realized P&L when valid receipts are reordered.
    # Bind the local order to observed venue occurrence, not fill IDs,
    # timestamps or receipt arrival order. The preflight separately checks
    # book reconstruction; neither check authenticates historical continuity.
    # The bounded book groups every BUY before the first SELL. Refuse
    # observed venue histories it cannot faithfully reconstruct, even if
    # receipt maps, cash and the SELL subsequence agree. Never broaden
    # legacy posting or repair evidence here.
    seen_sell = False
    for event in events:
        if event[3] != "FILLED":
            continue
        if event[5] in expected_sells:
            seen_sell = True
        else:
            _require(event[5] in expected_buys and not seen_sell)
    observed_sell_ids = tuple(row[5] for row in events
                              if row[3] == "FILLED" and row[5] in expected_sells)
    posted_sell_ids = tuple(row[0] for row in db.execute(
        "SELECT id FROM main.hypothetical_sells ORDER BY sequence"))
    _require(posted_sell_ids == observed_sell_ids)
