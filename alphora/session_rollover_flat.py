"""Inert, cash-only opening-equity consistency preflight for P0 #42.

Not a rollover service or authenticated evidence issuer. The caller must
independently obtain and pin the durable book/ledger/venue views, receipt
provenance and clock. A flat portfolio is deliberately the only supported
case: prior closing equity is not generally next opening equity for holdings.
No mutation, order dispatch, halt clearing or runtime integration.
"""
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal as D, DecimalException, Inexact, localcontext
import hashlib
import json
import re

from .broker.base import BrokerAccountSnapshot
from .orders import OrderLedger
from .paper_config import PaperRiskConfig
from .reservations import OfflineReservations, PaperBookSnapshot
from .session_equity import SessionEquityCheckpoint, SessionEquityState
from .session_rollover_calendar import verify_rollover_calendar

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_CENT = D("0.01")


@dataclass(frozen=True)
class FlatBoundaryView:
    as_of: datetime
    book: PaperBookSnapshot
    venue: BrokerAccountSnapshot
    venue_positions: tuple
    venue_open_orders: tuple
    ledger_open_orders: tuple
    source_receipt: str


@dataclass(frozen=True)
class FlatOpeningCandidate:
    previous_session: str
    next_session: str
    opening_equity: D
    expected_revision: int
    receipt: str
    # Preserve the original source identity alongside the derived digest.
    # The future atomic owner must durably retain both, not just receipt.
    opening_source_receipt: str


def _hash(value):
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValueError("INVALID_FLAT_ROLLOVER_RECEIPT")
    return value


def _utc(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("INVALID_FLAT_ROLLOVER_TIME")
    try:
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("INVALID_FLAT_ROLLOVER_TIME") from exc


def _cents(value, *, signed=False):
    if type(value) is not D or not value.is_finite():
        raise ValueError("INVALID_FLAT_ROLLOVER_MONEY")
    parts = value.as_tuple()
    if len(parts.digits) > 64 or not -64 <= parts.exponent <= 64:
        raise ValueError("INVALID_FLAT_ROLLOVER_MONEY")
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.traps[Inexact] = True
            if not signed and value < 0:
                raise ValueError("INVALID_FLAT_ROLLOVER_MONEY")
            result = value.quantize(_CENT)
            return D("0.00") if result == 0 else result
    except DecimalException as exc:
        raise ValueError("INVALID_FLAT_ROLLOVER_MONEY") from exc


def _empty(value):
    return type(value) is tuple and not value


def _boundary(view, state, when):
    if type(view) is not FlatBoundaryView or _utc(view.as_of) != when:
        raise ValueError("FLAT_ROLLOVER_BOUNDARY_MISMATCH")
    _hash(view.source_receipt)
    book, venue = view.book, view.venue
    if (type(book) is not PaperBookSnapshot
            or type(venue) is not BrokerAccountSnapshot
            or book.session_id != state.session_id or book.halted is not False
            or type(venue.mode) is not str or venue.mode != "paper"):
        raise ValueError("FLAT_ROLLOVER_UNSAFE_STATE")
    if not all(_empty(x) for x in (book.positions, book.pending,
                                   view.venue_positions, view.venue_open_orders,
                                   view.ledger_open_orders)):
        raise ValueError("FLAT_ROLLOVER_EXPOSURE_UNSUPPORTED")
    # Both the durable book and venue must carry the same prior-session
    # opening baseline as the checkpoint. Equal cash and cumulative P&L
    # alone do not establish the daily-loss denominator.
    if _cents(book.session_open_equity) != _cents(state.opening_equity):
        raise ValueError("FLAT_ROLLOVER_BOOK_OPENING_EQUITY_MISMATCH")
    cash = _cents(book.cash)
    realized = _cents(book.realized_pnl, signed=True)
    amounts = tuple(_cents(x) for x in (
        book.available_cash, venue.cash, venue.available_cash, venue.equity))
    if (cash <= 0 or cash != state.last_equity
            or any(x != cash for x in amounts)
            or _cents(book.reserved_cash) != 0
            or _cents(venue.reserved_cash) != 0
            or _cents(venue.session_open_equity) != state.opening_equity):
        raise ValueError("FLAT_ROLLOVER_CASH_MISMATCH")
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        if _cents(venue.day_pnl, signed=True) != cash - state.opening_equity:
            raise ValueError("FLAT_ROLLOVER_CASH_MISMATCH")
        # A flat book with no external flows has cumulative realized P&L
        # equal to cash minus the original capital, not the current
        # session's opening equity. Identical but inconsistent close/open
        # P&L views must not be accepted simply because they agree.
        if realized != cash - _cents(state.policy.starting_equity_usd):
            raise ValueError("FLAT_ROLLOVER_REALIZED_PNL_MISMATCH")
    return cash, realized


def preflight_flat_opening(
    state, closing, opening, *, calendar, expected_calendar_sha256,
    expected_venue_mic, next_session, expected_final_mark_receipt,
    expected_opening_receipt, expected_policy_receipt,
):
    """Compare independently captured *pre-transition* close/open views.

    Requires the exact next open (not an earlier close substituted for
    opening), no held positions or open/pending orders anywhere, unchanged
    reconciled cash and cumulative realized P&L consistent with the original
    capital (no external flows). The next-session ledger/book has not
    been switched yet. Deposits, withdrawals, corporate actions, unknown
    receipts, FATAL reconciliation and concurrency still require independent
    durable verification. Both boundary receipt pins must be obtained
    independently of the views. A returned candidate NEVER authorizes rollover.
    """
    _hash(expected_final_mark_receipt)
    _hash(expected_opening_receipt)
    _hash(expected_policy_receipt)
    if (type(state) is not SessionEquityState or state.halted is not False
            or type(state.revision) is not int or state.revision < 1
            or type(state.observations) is not int or state.observations < 1
            or state.revision < state.observations
            or state.last_mark_receipt != expected_final_mark_receipt
            or state.policy_receipt != expected_policy_receipt
            or type(state.policy) is not PaperRiskConfig
            or state.policy.receipt() != expected_policy_receipt):
        raise ValueError("FLAT_ROLLOVER_CHECKPOINT_MISMATCH")
    _hash(state.opening_receipt)
    prior_open = _cents(state.opening_equity)
    final_cash = _cents(state.last_equity)
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        if prior_open <= 0 or final_cash <= prior_open * (D(1) - state.policy.daily_loss_fraction):
            raise ValueError("FLAT_ROLLOVER_CHECKPOINT_MISMATCH")
    if type(closing) is not FlatBoundaryView or type(opening) is not FlatBoundaryView:
        raise ValueError("FLAT_ROLLOVER_BOUNDARY_MISMATCH")
    window = verify_rollover_calendar(
        calendar, expected_calendar_sha256=expected_calendar_sha256,
        expected_venue_mic=expected_venue_mic, previous_session=state.session_id,
        next_session=next_session, final_mark_at=closing.as_of,
        rollover_at=opening.as_of,
    )
    if closing.source_receipt != expected_final_mark_receipt:
        raise ValueError("FLAT_ROLLOVER_FINAL_RECEIPT_MISMATCH")
    if opening.source_receipt != expected_opening_receipt:
        raise ValueError("FLAT_ROLLOVER_OPENING_RECEIPT_MISMATCH")
    if closing.source_receipt == opening.source_receipt:
        raise ValueError("FLAT_ROLLOVER_REUSED_BOUNDARY_RECEIPT")
    cash, realized = _boundary(closing, state, window.previous_close_utc)
    if _boundary(opening, state, window.next_open_utc) != (cash, realized):
        raise ValueError("FLAT_ROLLOVER_CASH_MISMATCH")
    # Domain-separated deterministic consistency receipt; it is not a
    # signature or an authentication of any caller-provided evidence.
    payload = ["flat-opening-candidate-v2", window.venue_mic,
               window.calendar_sha256, state.session_id, next_session,
               window.previous_close_utc.isoformat(), window.next_open_utc.isoformat(),
               state.revision, state.observations, state.opening_receipt,
               format(prior_open, "f"), expected_final_mark_receipt, expected_policy_receipt,
               closing.source_receipt, opening.source_receipt,
               format(cash, "f"), format(realized, "f")]
    receipt = hashlib.sha256(json.dumps(
        payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
    return FlatOpeningCandidate(state.session_id, next_session, cash,
                                state.revision, receipt, opening.source_receipt)


def _verify_flat_ledger_locked(book, ledger, session_id, previous_close):
    """Compare actual terminal ledger and accounting receipts under both locks.

    This is deliberately a read-only consistency check, not a recovery
    mechanism or proof of venue settlement. Never repair a missing receipt.
    """
    orders = ledger._verify()
    session = ledger._db.execute(
        "SELECT value FROM ledger_meta WHERE key='session_id'"
    ).fetchone()
    if session != (session_id,) or ledger.session_id != session_id:
        raise ValueError("FLAT_ROLLOVER_LEDGER_SESSION_MISMATCH")
    if any(order.status not in ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")
           for order in orders.values()):
        raise ValueError("FLAT_ROLLOVER_EXPOSURE_UNSUPPORTED")
    # A currently flat, terminal ledger cannot retroactively prove the
    # previous close if any persisted activity is later than that cutoff.
    # Even a zero-fill rejection can hide an intervening dispatch attempt.
    # Inspect the verified event history, not only mutable order timestamps.
    cutoff = _utc(previous_close)
    if any(_utc(order.created_at) > cutoff or _utc(order.updated_at) > cutoff
           for order in orders.values()):
        raise ValueError("FLAT_ROLLOVER_POST_CLOSE_ACTIVITY")
    histories = {}
    for (canonical,) in ledger._db.execute(
        "SELECT canonical FROM order_events ORDER BY sequence"
    ):
        event = json.loads(canonical)
        occurred = datetime.fromisoformat(event["occurred_at"])
        if _utc(occurred) > cutoff:
            raise ValueError("FLAT_ROLLOVER_POST_CLOSE_ACTIVITY")
        histories.setdefault(event["client_order_id"], []).append(event["kind"])
    # Flat balances and identical fill receipts do not bind the original
    # BUY reservation to the ledger's order terms. Even a cancelled,
    # zero-fill reservation needs an identified terminal ledger order;
    # an orphan cannot prove its lifecycle at the boundary. Ledger-only
    # zero-fill rejections can legitimately precede any reservation.
    bound_buys = set()
    for ident, symbol, qty, limit, stop, filled, status in book._db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,filled,status "
        "FROM buy_intents"
    ):
        order = orders.get(ident)
        if (order is None or order.side != "BUY" or order.symbol != symbol
                or order.qty != qty or order.limit_price != D(limit)
                or order.stop_price != D(stop) or order.filled != filled
                or (status == "FILLED") != (order.status == "FILLED")
                or status not in ("FILLED", "CANCELLED")):
            raise ValueError("FLAT_ROLLOVER_BUY_INTENT_MISMATCH")
        bound_buys.add(ident)
    expected = {}
    for row in ledger._db.execute(
        "SELECT fill_id,client_order_id,qty,price,fee,occurred_at FROM order_fills"
    ):
        fill = ledger._fill_view(row)
        if _utc(fill.occurred_at) > cutoff:
            raise ValueError("FLAT_ROLLOVER_POST_CLOSE_ACTIVITY")
        order = orders[fill.client_order_id]
        expected[fill.fill_id] = (
            order.side, order.symbol,
            order.client_order_id if order.side == "BUY" else None,
            fill.qty, fill.price, fill.fee,
        )
    actual = {}
    for ident, intent, symbol, qty, price, fee in book._db.execute(
        "SELECT f.id,f.intent_id,b.symbol,f.qty,f.price,f.fee "
        "FROM hypothetical_fills f JOIN buy_intents b ON b.id=f.intent_id"
    ):
        actual[ident] = ("BUY", symbol, intent, qty, D(price), D(fee))
    for ident, symbol, qty, price, fee in book._db.execute(
        "SELECT id,symbol,qty,price,fee FROM hypothetical_sells"
    ):
        if ident in actual:
            raise ValueError("FLAT_ROLLOVER_SETTLEMENT_MISMATCH")
        actual[ident] = ("SELL", symbol, None, qty, D(price), D(fee))
    if expected != actual:
        raise ValueError("FLAT_ROLLOVER_SETTLEMENT_MISMATCH")
    # The reverse direction matters even for zero fills. Only a ledger
    # history consisting of creation and direct rejection can qualify
    # for the pre-dispatch rejection exception. Terminal status alone
    # cannot erase a prior SENT/ACKED or other lifecycle event.
    for ident, order in orders.items():
        if order.side == "BUY" and ident not in bound_buys:
            if (order.status != "REJECTED" or order.filled != 0
                    or order.broker_order_id is not None
                    or histories.get(ident) != ["CREATED", "REJECTED"]):
                raise ValueError("FLAT_ROLLOVER_BUY_INTENT_MISMATCH")


def recheck_flat_opening_on_book(
    book, closing, opening, *, expected_candidate, calendar,
    expected_calendar_sha256, expected_venue_mic, next_session,
    expected_final_mark_receipt, expected_opening_receipt,
    expected_policy_receipt, ledger=None,
):
    """Inert same-store recheck, not a cross-store fence or rollover.

    Hold the actual book's SQLite write lock while reading its durable
    checkpoint, reconciliation guard, policy and reconstructed portfolio.
    Do not bootstrap missing state or accept a caller-supplied checkpoint.
    The returned candidate is only evidence as of this transaction; the
    separate ledger and venue still need a shared settlement/dispatch fence.
    If an actual OrderLedger is supplied, additionally hold its write lock
    and check every terminal fill against durable book receipts, rejecting
    ledger activity after the pinned previous close. Both locks
    are released on return; even this stronger check is not a venue fence.
    No session, halt, receipt or book metadata is changed here.
    """
    if (type(book) is not OfflineReservations
            or type(expected_candidate) is not FlatOpeningCandidate):
        raise ValueError("FLAT_ROLLOVER_BOOK_EVIDENCE_REQUIRED")
    if type(closing) is not FlatBoundaryView or type(opening) is not FlatBoundaryView:
        raise ValueError("FLAT_ROLLOVER_BOUNDARY_MISMATCH")
    # The current book owns this connection and transaction. The checkpoint
    # joins it using its savepoint mechanism; a second database connection
    # or independently captured book snapshot would not provide this lock.
    if ledger is not None and type(ledger) is not OrderLedger:
        raise ValueError("FLAT_ROLLOVER_LEDGER_EVIDENCE_REQUIRED")
    with ExitStack() as locks:
        locks.enter_context(book._write())
        if ledger is not None:
            locks.enter_context(ledger._write())
        return _recheck_flat_opening_locked(
            book, closing, opening, state=SessionEquityCheckpoint(book._db).snapshot(),
            expected_candidate=expected_candidate, calendar=calendar,
            expected_calendar_sha256=expected_calendar_sha256,
            expected_venue_mic=expected_venue_mic, next_session=next_session,
            expected_final_mark_receipt=expected_final_mark_receipt,
            expected_opening_receipt=expected_opening_receipt,
            expected_policy_receipt=expected_policy_receipt, ledger=ledger,
        )


def _recheck_flat_opening_locked(
        book, closing, opening, *, state, expected_candidate, calendar,
        expected_calendar_sha256, expected_venue_mic, next_session,
        expected_final_mark_receipt, expected_opening_receipt,
        expected_policy_receipt, ledger):
    """Read-only common validation; the caller holds the required locks."""
    if (state.revision != expected_candidate.expected_revision
            or state.session_id != expected_candidate.previous_session):
        raise ValueError("STALE_SESSION_REVISION")
    actual = book._snapshot()
    if book._guard_state()[0] != "CLEAR" or actual.halted:
        raise ValueError("FLAT_ROLLOVER_UNSAFE_STATE")
    if (book._meta("risk_policy") != state.policy.risk_policy().fingerprint()
            or _cents(D(book._meta("starting_cash"))) !=
            _cents(state.policy.starting_equity_usd)):
        raise ValueError("FLAT_ROLLOVER_BOOK_POLICY_MISMATCH")
    if _cents(actual.session_open_equity) != _cents(state.opening_equity):
        raise ValueError("FLAT_ROLLOVER_BOOK_OPENING_EQUITY_MISMATCH")
    if actual != opening.book or actual != closing.book:
        raise ValueError("FLAT_ROLLOVER_BOOK_SNAPSHOT_MISMATCH")
    candidate = preflight_flat_opening(
        state, closing, opening, calendar=calendar,
        expected_calendar_sha256=expected_calendar_sha256,
        expected_venue_mic=expected_venue_mic, next_session=next_session,
        expected_final_mark_receipt=expected_final_mark_receipt,
        expected_opening_receipt=expected_opening_receipt,
        expected_policy_receipt=expected_policy_receipt,
    )
    if candidate != expected_candidate:
        raise ValueError("FLAT_ROLLOVER_CANDIDATE_MISMATCH")
    # An asserted next-open timestamp and matching caller pin do not make
    # a retained checkpoint receipt new evidence. Check under the same
    # serialized book lock, including non-final marks and earlier openings.
    # The candidate digest is also a potential persisted opening receipt.
    for receipt in (opening.source_receipt, candidate.receipt):
        if book._db.execute(
                "SELECT 1 FROM main.session_equity_marks WHERE receipt=? "
                "UNION ALL SELECT 1 FROM main.session_equity_genesis "
                "WHERE opening_receipt=? "
                "UNION ALL SELECT 1 FROM main.session_equity_rollovers "
                "WHERE opening_receipt=? OR opening_source_receipt=? LIMIT 1",
                (receipt, receipt, receipt, receipt)).fetchone() is not None:
            raise ValueError("FLAT_ROLLOVER_RETAINED_OPENING_RECEIPT")
    if ledger is not None:
        _verify_flat_ledger_locked(book, ledger, state.session_id, closing.as_of)
    return candidate


def recheck_flat_opening_in_owner_transaction(
        db, book, ledger, closing, opening, *, expected_epoch,
        authority_id, account_digest, generation, expected_candidate,
        calendar, expected_calendar_sha256, expected_venue_mic, next_session,
        expected_final_mark_receipt, expected_opening_receipt,
        expected_policy_receipt):
    """Join a common financial owner's existing serialized write transaction.

    Unlike the legacy two-store comparison, both actual handles must use the
    exact owner connection, and ledger verification cannot be omitted.
    The owner must acquire BEGIN IMMEDIATE, authenticate all evidence, check
    the actual venue and unresolved work, and poison its transaction on any
    failure. in_transaction is only a misuse check, not a writer capability.
    This function does not start or commit a financial transaction, mutate the
    active epoch, permit admission, or establish independent restore safety.
    """
    from .session_equity_history import revalidate_equity_epoch_in_transaction

    if (type(book) is not OfflineReservations or type(ledger) is not OrderLedger
            or book._db is not db or ledger._db is not db
            or not db.in_transaction):
        raise ValueError("FLAT_ROLLOVER_COMMON_OWNER_REQUIRED")
    topology = tuple(db.execute("PRAGMA database_list"))
    if (len(topology) != 1 or topology[0][1] != "main"
            or not topology[0][2]):
        raise ValueError("FLAT_ROLLOVER_COMMON_OWNER_REQUIRED")
    if type(expected_candidate) is not FlatOpeningCandidate:
        raise ValueError("FLAT_ROLLOVER_BOOK_EVIDENCE_REQUIRED")
    if type(closing) is not FlatBoundaryView or type(opening) is not FlatBoundaryView:
        raise ValueError("FLAT_ROLLOVER_BOUNDARY_MISMATCH")
    identity = dict(authority_id=authority_id, account_digest=account_digest,
                    generation=generation)
    current = revalidate_equity_epoch_in_transaction(db, expected_epoch, **identity)
    candidate = _recheck_flat_opening_locked(
        book, closing, opening, state=current.state,
        expected_candidate=expected_candidate, calendar=calendar,
        expected_calendar_sha256=expected_calendar_sha256,
        expected_venue_mic=expected_venue_mic, next_session=next_session,
        expected_final_mark_receipt=expected_final_mark_receipt,
        expected_opening_receipt=expected_opening_receipt,
        expected_policy_receipt=expected_policy_receipt, ledger=ledger,
    )
    revalidate_equity_epoch_in_transaction(db, current, **identity)
    return candidate
