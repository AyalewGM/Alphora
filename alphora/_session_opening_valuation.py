"""P0 #42: read-only opening valuation/lineage contract, not rollover authority.

The future common financial owner must authenticate the predecessor and source
pins independently, under its transaction, and verify all obligations and
vetoes. This module performs no SQL, execution, admission or halt reset.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re

from ._exact_valuation import (
    MAX_POSITIONS, MAX_SHARES, AGGREGATE_CAP, as_decimal, cash_scaled,
    encode_valuation, quote_scaled, policy_scaled, loss_required,
)
from .session_equity import SessionEquityState, _receipt, _policy_record
from .session_rollover_calendar import verify_rollover_calendar

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")


@dataclass(frozen=True)
class OpeningMark:
    symbol: str
    price: Decimal
    observed_at: datetime
    source_receipt: str


@dataclass(frozen=True)
class OpeningValuation:
    previous_session: str
    next_session: str
    predecessor_revision: int
    previous_close_equity: Decimal
    opening_equity: Decimal
    overnight_change: Decimal
    evidence_receipt: str


def _utc(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("INVALID_OPENING_MARK_TIME")
    return value.astimezone(timezone.utc)


def _symbol(value):
    if type(value) is not str or _SYMBOL.fullmatch(value) is None:
        raise ValueError("INVALID_OPENING_SYMBOL")
    return value


def inspect_opening_valuation(
    prior, *, next_session, calendar, expected_calendar_sha256,
    expected_venue_mic, final_mark_at, opening_at, cash, positions, marks,
    predecessor_financial_receipt, expected_revision, expected_evidence_receipt,
):
    """Compare a complete opening valuation to an independently retained pin.

    Inputs are canonical offline evidence, not attestations of authenticity.
    Positions are (symbol, integer shares) pairs. Marks must cover exactly
    those positions at the verified opening instant, with source receipts.
    No rounding to fit the current cent-only checkpoint is permitted.
    The returned plan is NOT permission to mutate any store.
    """
    _receipt(predecessor_financial_receipt)
    _receipt(expected_evidence_receipt)
    if (type(prior) is not SessionEquityState
            or type(prior.revision) is not int or prior.revision < 1
            or type(expected_revision) is not int
            or expected_revision != prior.revision
            or type(prior.observations) is not int or prior.observations < 1
            or prior.observations > prior.revision
            or prior.halted is not False
            or prior.permanent_veto_reason is not None
            or prior.permanent_veto_revision is not None):
        raise ValueError("UNVERIFIED_OPENING_PREDECESSOR")
    _receipt(prior.opening_receipt)
    _receipt(prior.last_mark_receipt)
    _, policy_receipt, policy = _policy_record(prior.policy)
    if policy_receipt != prior.policy_receipt:
        raise ValueError("OPENING_POLICY_PIN_MISMATCH")
    previous_open = cash_scaled(prior.opening_equity)
    previous_close = cash_scaled(prior.last_equity)
    if loss_required(previous_open, previous_close,
                     policy_scaled(policy.daily_loss_fraction)):
        raise ValueError("PERSISTED_SAFETY_HALT")
    window = verify_rollover_calendar(
        calendar, expected_calendar_sha256=expected_calendar_sha256,
        expected_venue_mic=expected_venue_mic,
        previous_session=prior.session_id, next_session=next_session,
        final_mark_at=final_mark_at, rollover_at=opening_at)
    if _utc(opening_at) != window.next_open_utc:
        raise ValueError("OPENING_INSTANT_REQUIRED")
    if (type(positions) is not tuple or type(marks) is not tuple
            or len(positions) > MAX_POSITIONS or len(marks) != len(positions)):
        raise ValueError("INCOMPLETE_OPENING_MARKS")
    quantities = {}
    for position in positions:
        if type(position) is not tuple or len(position) != 2:
            raise ValueError("INVALID_OPENING_POSITION")
        symbol, quantity = position
        _symbol(symbol)
        if (symbol in quantities or type(quantity) is not int
                or not 0 < quantity <= MAX_SHARES):
            raise ValueError("INVALID_OPENING_POSITION")
        quantities[symbol] = quantity
    cash_units = cash_scaled(cash)
    equity = cash_units
    entries = {}
    for mark in marks:
        if type(mark) is not OpeningMark:
            raise ValueError("INVALID_OPENING_MARK")
        symbol = _symbol(mark.symbol)
        if (symbol not in quantities or symbol in entries
                or _utc(mark.observed_at) != window.next_open_utc):
            raise ValueError("INCOMPLETE_OR_STALE_OPENING_MARK")
        _receipt(mark.source_receipt)
        price = quote_scaled(mark.price)
        equity += quantities[symbol] * price
        entries[symbol] = [symbol, quantities[symbol],
                           encode_valuation(price), mark.source_receipt]
    if entries.keys() != quantities.keys() or not 0 < equity < AGGREGATE_CAP:
        raise ValueError("INVALID_OPENING_EQUITY")
    # Current checkpoint supports cents only. Reject rather than round.
    cash_scaled(as_decimal(equity))
    payload = {
        "domain": "alphora-paper-opening-valuation-v1",
        "previous_session": prior.session_id, "next_session": next_session,
        "previous_revision": expected_revision,
        "previous_opening_receipt": prior.opening_receipt,
        "previous_mark_receipt": prior.last_mark_receipt,
        "previous_opening_equity": encode_valuation(previous_open),
        "previous_close_equity": encode_valuation(previous_close),
        "policy_receipt": policy_receipt,
        "predecessor_financial_receipt": predecessor_financial_receipt,
        "calendar_receipt": window.calendar_sha256, "venue": window.venue_mic,
        "previous_close_at": window.previous_close_utc.isoformat(),
        "opening_at": window.next_open_utc.isoformat(),
        "cash": encode_valuation(cash_units),
        "positions": [entries[symbol] for symbol in sorted(entries)],
        "opening_equity": encode_valuation(equity),
    }
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")).hexdigest()
    if digest != expected_evidence_receipt:
        raise ValueError("OPENING_EVIDENCE_PIN_MISMATCH")
    return OpeningValuation(prior.session_id, next_session, expected_revision,
                            as_decimal(previous_close), as_decimal(equity),
                            as_decimal(equity - previous_close), digest)
