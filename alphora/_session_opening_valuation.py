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
    received_at: datetime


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
    expected_venue_mic, final_mark_at, final_mark_received_at, opening_at,
    decision_cutoff, cash, positions, marks,
    predecessor_financial_receipt, expected_revision, expected_evidence_receipt,
    closing_marks=(),
):
    """Compare a complete opening valuation to an independently retained pin.

    Inputs are canonical offline evidence, not attestations of authenticity.
    Positions are (symbol, integer shares) pairs. Marks must cover exactly
    those positions at the verified opening instant, with source receipts.
    A retained-position book also requires one closing mark per durable
    position at the previous verified close, bound into the evidence pin.
    OpeningMark is the shared timestamped quote record for both boundaries.
    Availability timestamps must precede the pinned decision cutoff. They
    are claims until verified against independently retained source records.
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
    cutoff = _utc(decision_cutoff)
    final_received = _utc(final_mark_received_at)
    next_close = _utc(next(day.closes_at for day in calendar.days
                           if day.day.isoformat() == next_session))
    if (not window.next_open_utc <= cutoff < next_close
            or not window.previous_close_utc <= final_received <= window.next_open_utc):
        raise ValueError("OPENING_DECISION_CHRONOLOGY_UNVERIFIED")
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
    # A non-flat checkpoint's last equity is not sufficient evidence of
    # its final close. Recompute from the same reconciled holdings and
    # independently pinned closing quotes, without rounding.
    if type(closing_marks) is not tuple or len(closing_marks) != len(quantities):
        raise ValueError("INCOMPLETE_CLOSING_MARKS")
    closing_entries = {}
    closing_equity = cash_units
    for mark in closing_marks:
        if type(mark) is not OpeningMark:
            raise ValueError("INVALID_CLOSING_MARK")
        symbol = _symbol(mark.symbol)
        if (symbol not in quantities or symbol in closing_entries
                or _utc(mark.observed_at) != window.previous_close_utc):
            raise ValueError("INCOMPLETE_OR_STALE_CLOSING_MARK")
        received = _utc(mark.received_at)
        if not window.previous_close_utc <= received <= final_received:
            raise ValueError("CLOSING_MARK_UNAVAILABLE_AT_OBSERVATION")
        _receipt(mark.source_receipt)
        price = quote_scaled(mark.price)
        closing_equity += quantities[symbol] * price
        closing_entries[symbol] = [symbol, quantities[symbol],
                                   encode_valuation(price), mark.source_receipt,
                                   received.isoformat()]
    if closing_entries.keys() != quantities.keys() or closing_equity != previous_close:
        raise ValueError("OPENING_CLOSE_EQUITY_MISMATCH")
    equity = cash_units
    entries = {}
    for mark in marks:
        if type(mark) is not OpeningMark:
            raise ValueError("INVALID_OPENING_MARK")
        symbol = _symbol(mark.symbol)
        if (symbol not in quantities or symbol in entries
                or _utc(mark.observed_at) != window.next_open_utc):
            raise ValueError("INCOMPLETE_OR_STALE_OPENING_MARK")
        received = _utc(mark.received_at)
        if not window.next_open_utc <= received <= cutoff:
            raise ValueError("OPENING_MARK_UNAVAILABLE_AT_DECISION")
        _receipt(mark.source_receipt)
        price = quote_scaled(mark.price)
        equity += quantities[symbol] * price
        entries[symbol] = [symbol, quantities[symbol],
                           encode_valuation(price), mark.source_receipt,
                           received.isoformat()]
    if entries.keys() != quantities.keys() or not 0 < equity < AGGREGATE_CAP:
        raise ValueError("INVALID_OPENING_EQUITY")
    # Current checkpoint supports cents only. Reject rather than round.
    cash_scaled(as_decimal(equity))
    payload = {
        "domain": "alphora-paper-opening-valuation-v2",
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
        "final_mark_received_at": final_received.isoformat(),
        "decision_cutoff": cutoff.isoformat(),
        "cash": encode_valuation(cash_units),
        "positions": [entries[symbol] for symbol in sorted(entries)],
        "opening_equity": encode_valuation(equity),
    }
    # Flat v2 pins retain their existing representation. Non-flat v2 pins
    # cannot authenticate close quotes; require a distinct evidence domain.
    if quantities:
        payload["domain"] = "alphora-paper-opening-valuation-v3"
        payload["closing_positions"] = [closing_entries[s] for s in sorted(closing_entries)]
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")).hexdigest()
    if digest != expected_evidence_receipt:
        raise ValueError("OPENING_EVIDENCE_PIN_MISMATCH")
    return OpeningValuation(prior.session_id, next_session, expected_revision,
                            as_decimal(previous_close), as_decimal(equity),
                            as_decimal(equity - previous_close), digest)


def _inspect_common_owner_opening_locked(
    db, *, owner, expected_catalog, previous_session, venue_config,
    settled_policy_revision, predecessor_financial_receipt, origin_history_pin,
    **opening_evidence,
):
    """Use the actual common writer's read-only check, not a bare SQLite tx.

    Only trusted internal owners may call this prerequisite. The owner is
    acquired by the existing BEGIN IMMEDIATE seam; a caller-held deferred
    transaction cannot enter that seam. Failure poisons the whole owner.
    This neither authenticates pins nor grants mutation/rollover authority.
    """
    from ._financial_transaction import _FinancialWrite
    from ._scoped_financial_transaction import _ScopedFinancialWrite

    underlying = owner._tx if type(owner) is _ScopedFinancialWrite else owner
    if type(underlying) is not _FinancialWrite or underlying._db is not db:
        raise ValueError("OPENING_COMMON_OWNER_REQUIRED")
    return owner.check(
        _inspect_opening_snapshot_locked, db, expected_catalog=expected_catalog,
        previous_session=previous_session, venue_config=venue_config,
        settled_policy_revision=settled_policy_revision,
        predecessor_financial_receipt=predecessor_financial_receipt,
        origin_history_pin=origin_history_pin, **opening_evidence)


def _inspect_opening_snapshot_locked(
    db, *, expected_catalog, previous_session, venue_config,
    settled_policy_revision, predecessor_financial_receipt, origin_history_pin,
    **opening_evidence,
):
    """Read-only rollover prerequisite on the existing common financial owner.

    Invoke through tx.check on its serialized writer. Neither this check nor
    the result authorizes rollover. Independently authenticated external pins,
    owner/file identity, operation finalization and all external vetoes are
    still required. The initial supported predecessor contains only fully
    posted orders (or no orders); cancelled/expired/partial history fails closed.
    Cash and quantities are derived from the durable book, never caller values.
    """
    from ._financial_preflight import (
        _financial_state_commitment_locked, _require_financial_snapshot_locked,
    )
    from .orders import OrderLedger
    from .reservations import OfflineReservations
    from .paper_config import PaperRiskConfig
    from .risk import DEFAULT_RISK_POLICY, INITIAL_EQUITY
    from .session_equity import SessionEquityCheckpoint

    _receipt(predecessor_financial_receipt)
    if (type(settled_policy_revision) is not str
            or not settled_policy_revision.strip()):
        raise ValueError("FINANCIAL_SETTLED_POLICY_REQUIRED")
    _require_financial_snapshot_locked(
        db, expected_catalog, session_id=previous_session,
        venue_config=venue_config, settled_policy_revision=settled_policy_revision)
    if (_financial_state_commitment_locked(db, expected_catalog)
            != predecessor_financial_receipt):
        raise ValueError("OPENING_FINANCIAL_PREDECESSOR_MISMATCH")
    if type(origin_history_pin) is not tuple or len(origin_history_pin) != 2:
        raise ValueError("OPENING_ORIGIN_HISTORY_PIN_REQUIRED")
    ledger = OrderLedger.__new__(OrderLedger)
    ledger._db = db
    ledger._session = previous_session
    ledger._require_origin_history_locked(
        expected_session=previous_session, legacy_prefix_count=origin_history_pin[0],
        expected_prefix_receipt=origin_history_pin[1])
    book = OfflineReservations._from_bound_connection(
        db, session_id=previous_session, policy=DEFAULT_RISK_POLICY)
    snapshot = book._snapshot()
    prior = SessionEquityCheckpoint(db)._snapshot_in_transaction()
    if prior.session_id != previous_session or snapshot.session_id != previous_session:
        raise ValueError("SESSION_MISMATCH")
    # The current common financial owner is still default-policy and
    # single-session only. A structurally valid checkpoint (even one
    # covered by a matching store digest) cannot establish a different
    # opening baseline or effective policy for this book. Do not let a
    # prospective rollover plan bridge two inconsistent authorities.
    if prior.policy != PaperRiskConfig() or prior.opening_equity != INITIAL_EQUITY:
        raise ValueError("OPENING_BOOK_CHECKPOINT_POLICY_OR_BASELINE_MISMATCH")
    if (book._guard_state() != ("CLEAR", None)
            or snapshot.halted or snapshot.pending or snapshot.reserved_cash != Decimal(0)
            or db.execute("SELECT 1 FROM main.orders WHERE status != 'FILLED' LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM main.buy_intents WHERE status != 'FILLED' LIMIT 1").fetchone()):
        raise ValueError("OPENING_OBLIGATIONS_OR_HALT_UNRESOLVED")
    # With no holdings and no pending obligations, the closing equity is
    # exactly durable cash. A matching store commitment cannot turn a stale
    # pre-liquidation mark into the final close of a fully settled book.
    # No external cash flows are supported by this bounded owner.
    if not snapshot.positions and prior.last_equity != snapshot.cash:
        raise ValueError("OPENING_FLAT_BOOK_CLOSE_MISMATCH")
    # Require all venue bindings to have a corresponding fully posted ledger
    # order. Full-fill economics and settlement cursor were checked above.
    ledger_ids = set(db.execute("SELECT broker_order_id FROM main.orders"))
    venue_ids = set(db.execute("SELECT broker_order_id FROM main.local_venue_order_v1"))
    if ledger_ids != venue_ids:
        raise ValueError("OPENING_VENUE_OBLIGATIONS_UNRESOLVED")
    return inspect_opening_valuation(
        prior, cash=snapshot.cash,
        positions=tuple((symbol, qty) for symbol, qty, _ in snapshot.positions),
        predecessor_financial_receipt=predecessor_financial_receipt,
        **opening_evidence)

@dataclass(frozen=True)
class PinnedRolloverPlan:
    """Provisional request identity, not an authorized or committed transition."""

    valuation: OpeningValuation
    registry_identity: tuple
    registry_revision: int
    predecessor_financial_receipt: str
    successor_financial_receipt: str
    origin_history_pin: tuple
    settled_policy_revision: str
    request_digest: str

    @property
    def boundary_request_digest(self):
        """Receipt-local identity, NOT the full-state registry request pin.

        The boundary row is included in the full successor commitment.
        Persisting request_digest in that row would require hashing the
        successor before its own request digest exists. This inner digest
        binds the same predecessor and opening evidence without the full
        successor. The externally pinned outer request still authenticates
        the complete successor including the boundary and its commitments.
        """
        return _rollover_boundary_digest(
            self.valuation, registry_identity=self.registry_identity,
            registry_revision=self.registry_revision,
            predecessor_financial_receipt=self.predecessor_financial_receipt,
            origin_history_pin=self.origin_history_pin,
            settled_policy_revision=self.settled_policy_revision)


def _rollover_request_fields(
    valuation, *, registry_identity, registry_revision,
    predecessor_financial_receipt, origin_history_pin, settled_policy_revision,
):
    return {
        "registry_identity": list(registry_identity),
        "registry_revision": registry_revision,
        "previous_session": valuation.previous_session,
        "next_session": valuation.next_session,
        "checkpoint_revision": valuation.predecessor_revision,
        "predecessor_financial_receipt": predecessor_financial_receipt,
        "opening_evidence_receipt": valuation.evidence_receipt,
        "origin_history_pin": list(origin_history_pin),
        "settled_policy_revision": settled_policy_revision,
    }


def _rollover_boundary_digest(valuation, **fields):
    """Derive a non-self-referential boundary identity; no authorization.

    An offline pin producer can derive this before staging the boundary.
    The protected writer must compare the actual full successor separately.
    """
    payload = _rollover_request_fields(valuation, **fields)
    payload["domain"] = "alphora-paper-rollover-boundary-v1"
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")).hexdigest()


def _bind_rollover_request(
    valuation, *, registry_identity, registry_revision,
    predecessor_financial_receipt, successor_financial_receipt,
    origin_history_pin, settled_policy_revision, expected_request_digest,
):
    """Bind a prospective CAS request to an externally retained digest.

    No registry reads, successor construction, mutation, or authentication
    are performed here. The future protected writer must authenticate the
    external digest and enrollment, stage precisely this successor, and
    recheck it at COMMIT. This helper must never grant admission.
    """
    from ._financial_operation_registry import _advanceable_revision
    from ._independent_veto_prepare import _identity

    if (type(valuation) is not OpeningValuation
            or type(registry_identity) is not tuple or len(registry_identity) != 3
            or registry_identity[0] == registry_identity[1]
            or type(origin_history_pin) is not tuple or len(origin_history_pin) != 2
            or type(origin_history_pin[0]) is not int
            or not 0 <= origin_history_pin[0] < 2**63
            or type(settled_policy_revision) is not str
            or not 0 < len(settled_policy_revision) <= 128
            or not settled_policy_revision.strip()):
        raise ValueError("INVALID_PINNED_ROLLOVER_REQUEST")
    for field in registry_identity:
        _identity(field)
    _advanceable_revision(registry_revision)
    for digest in (predecessor_financial_receipt, successor_financial_receipt,
                   origin_history_pin[1], valuation.evidence_receipt,
                   expected_request_digest):
        _receipt(digest)
    if predecessor_financial_receipt == successor_financial_receipt:
        raise ValueError("ROLLOVER_SUCCESSOR_MUST_CHANGE")
    payload = _rollover_request_fields(
        valuation, registry_identity=registry_identity,
        registry_revision=registry_revision,
        predecessor_financial_receipt=predecessor_financial_receipt,
        origin_history_pin=origin_history_pin,
        settled_policy_revision=settled_policy_revision)
    payload.update(domain="alphora-paper-rollover-request-v1",
                   successor_financial_receipt=successor_financial_receipt)
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")).hexdigest()
    if digest != expected_request_digest:
        raise ValueError("ROLLOVER_REQUEST_PIN_MISMATCH")
    return PinnedRolloverPlan(
        valuation, registry_identity, registry_revision,
        predecessor_financial_receipt, successor_financial_receipt,
        origin_history_pin, settled_policy_revision, digest)


def _inspect_pinned_rollover_request_locked(
    db, *, owner, registry_identity, registry_revision,
    successor_financial_receipt, expected_request_digest, **opening_evidence,
):
    """Verify valuation plus exact prospective transition under one owner.

    A valid request digest is only a prerequisite. It is not a trusted
    registry read or an executable CAS. In particular, no session may be
    advanced and no halt may be cleared on the basis of this result.
    A mismatched request poisons the same financial transaction owner.
    """
    valuation = _inspect_common_owner_opening_locked(
        db, owner=owner, **opening_evidence)
    return owner.check(
        _bind_rollover_request, valuation, registry_identity=registry_identity,
        registry_revision=registry_revision,
        predecessor_financial_receipt=opening_evidence["predecessor_financial_receipt"],
        successor_financial_receipt=successor_financial_receipt,
        origin_history_pin=opening_evidence["origin_history_pin"],
        settled_policy_revision=opening_evidence["settled_policy_revision"],
        expected_request_digest=expected_request_digest)

