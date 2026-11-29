"""Inert, cash-only opening-equity consistency preflight for P0 #42.

Not a rollover service or authenticated evidence issuer. The caller must
independently obtain and pin the durable book/ledger/venue views, receipt
provenance and clock. A flat portfolio is deliberately the only supported
case: prior closing equity is not generally next opening equity for holdings.
No mutation, order dispatch, halt clearing or runtime integration.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal as D, DecimalException, Inexact, localcontext
import hashlib
import json
import re

from .broker.base import BrokerAccountSnapshot
from .paper_config import PaperRiskConfig
from .reservations import PaperBookSnapshot
from .session_equity import SessionEquityState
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
                                state.revision, receipt)
