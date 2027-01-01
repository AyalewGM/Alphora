"""Deterministic, offline paper venue — the only BrokerAdapter implementation.

This adapter simulates a venue against caller-supplied marks. It never imports
a broker SDK, touches a network, or claims real execution quality. A mark is a
single asserted-executable price per symbol: there is no spread, queue
position, latency, or partial-fill modelling, and an accepted order fills
completely the first time its mark trades through the limit. Fills here are a
simplification — not evidence — of what any real venue would do.

Determinism: identical call sequences produce identical results, including
broker order ids. Time is caller-supplied (`at`); nothing reads a wall clock.
"""
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import (Context, Decimal as D, DecimalException, DivisionByZero,
                     Inexact, InvalidOperation, Overflow, ROUND_HALF_EVEN,
                     localcontext)
import re

from ..risk import INITIAL_EQUITY
from .base import (BrokerAccountSnapshot, BrokerOrderView, BrokerPosition,
                   CancelAck, DispatchAck, DispatchRequest, FillEvent,
                   SIDES, TIF)

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")
_BPS_DENOMINATOR = D(10_000)
_CENT = D("0.01")


def _venue_arithmetic_context(*, exact=False):
    """Fresh version-1 context; independent of caller and DefaultContext.

    Exact reservation and equity paths retain the Inexact trap. Existing
    simulated fill-price and average-cost rounding remains HALF_EVEN.
    """
    traps = [InvalidOperation, DivisionByZero, Overflow]
    if exact:
        traps.append(Inexact)
    return Context(prec=50, rounding=ROUND_HALF_EVEN, Emin=-999999,
                   Emax=999999, capitals=1, clamp=0, flags=[], traps=traps)


def _cents(value):
    if not _money(value, positive=False):
        raise ValueError("INVALID_MONEY")
    try:
        with localcontext(_venue_arithmetic_context()):
            return value.quantize(_CENT, rounding=ROUND_HALF_EVEN)
    except DecimalException as exc:
        raise ValueError("INVALID_MONEY") from exc



def _cent_average(total, qty):
    """Cent-rounded read-only per-share amount, isolated from caller context.

    Division may be recurring and cent rounding is intentional. Unlike
    reservation/equity accounting, the read model is permitted to round
    *only* the resulting per-share display value to the nearest cent.
    """
    with localcontext(_venue_arithmetic_context()):
        return _cents(total / qty)


def _slippage_factors(bps):
    """Construct both factors inside the caller's bounded exact venue context."""
    adjustment = bps / _BPS_DENOMINATOR
    return D(1) + adjustment, D(1) - adjustment


def _adjusted_price(mark, factor):
    """Exact rational product with one intentional HALF_EVEN cent rounding.

    Factors are constructed under the bounded exact venue context before
    entering this function; no intermediate Decimal product is rounded.
    """
    mn, md = mark.as_integer_ratio()
    fn, fd = factor.as_integer_ratio()
    divisor = md * fd
    quotient, remainder = divmod(mn * fn * 100, divisor)
    if remainder * 2 > divisor or (remainder * 2 == divisor and quotient % 2):
        quotient += 1
    whole, cents = divmod(quotient, 100)
    return _cents(D(f"{whole}.{cents:02d}"))


def _allocated_cost(cost, qty, held):
    """Exact rational proportional cost, rounded once to cents, HALF_EVEN."""
    numerator, denominator = cost.as_integer_ratio()
    divisor = denominator * held
    quotient, remainder = divmod(numerator * qty * 100, divisor)
    if remainder * 2 > divisor or (remainder * 2 == divisor and quotient % 2):
        quotient += 1
    whole, cents = divmod(quotient, 100)
    return D(f"{whole}.{cents:02d}")


def _money(value, *, positive=True):
    return isinstance(value, D) and value.is_finite() and (value > 0 if positive else value >= 0)


def _aware(value):
    return (isinstance(value, datetime) and value.tzinfo is not None
            and value.utcoffset() is not None)


@dataclass
class _Order:
    """Mutable venue-side record; never exposed directly."""
    broker_order_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: int
    limit_price: D
    status: str = "ACCEPTED"
    filled: int = 0
    fill_value: D = D(0)

    def view(self):
        avg = _cent_average(self.fill_value, self.filled) if self.filled else None
        return BrokerOrderView(self.broker_order_id, self.client_order_id,
                               self.symbol, self.side, self.qty,
                               self.limit_price, self.status, self.filled, avg)


class PaperBrokerAdapter:
    """Offline venue simulation with exact cash/share reservation accounting.

    Cash accounting: dispatching a BUY reserves qty*limit + fee; a fill debits
    the actual qty*price + fee; cancel/expiry releases the reservation. A SELL
    reserves shares (long-only: no naked short); a fill credits qty*price - fee
    and reduces cost basis at average cost. A SELL also reserves any fee
    deficit at its minimum execution price, without changing the fee itself.
    Equity is available only if every held position has a mark from the
    latest advance. Missing/stale marks fail closed, never fall back to cost.
    """

    mode = "paper"

    def __init__(self, *, starting_cash: D = INITIAL_EQUITY,
                 slippage_bps: D = D(0), fee_per_order: D = D(0)):
        if (not _money(starting_cash)
                or not _money(slippage_bps, positive=False)
                or slippage_bps >= _BPS_DENOMINATOR
                or not _money(fee_per_order, positive=False)):
            raise ValueError("INVALID_PAPER_VENUE_CONFIG")
        if (starting_cash != _cents(starting_cash)
                or fee_per_order != _cents(fee_per_order)):
            raise ValueError("INVALID_PAPER_VENUE_CONFIG")
        # A configuration accepted here must support the exact factors used
        # by matching, before any simulated order can reserve cash or shares.
        try:
            with localcontext(_venue_arithmetic_context(exact=True)):
                _slippage_factors(slippage_bps)
        except DecimalException as exc:
            raise ValueError("INVALID_PAPER_VENUE_CONFIG") from exc
        self._cash = _cents(starting_cash)
        self._session_open_equity = self._cash
        self._reserved = D(0)
        self._slippage_bps = slippage_bps
        self._fee = _cents(fee_per_order)
        self._positions = {}        # symbol -> [qty, cost]
        self._reserved_shares = {}  # symbol -> reserved qty for open sells
        self._orders = {}           # broker_order_id -> _Order
        self._by_client = {}        # client_order_id -> broker_order_id
        self._sequence = []         # broker_order_ids in dispatch order
        self._marks = {}            # symbol -> last supplied mark
        self._mark_times = {}       # symbol -> time at which mark was supplied
        self._latest_advance_at = None
        self._events = {}           # broker_order_id -> [FillEvent]

    # ---- venue state ----------------------------------------------------

    def _position(self, symbol):
        return self._positions.get(symbol, [0, D(0)])

    def _mark_value(self):
        for symbol, (qty, _cost) in self._positions.items():
            if not qty:
                continue
            marked_at = self._mark_times.get(symbol)
            if (symbol not in self._marks or marked_at is None
                    or self._latest_advance_at is None):
                raise ValueError("UNVERIFIED_OR_STALE_MARK")
            # Snapshot equity and daily P&L are risk-facing. Reuse the
            # absolute-time batch identity rule from require_fresh_mark:
            # same-ZoneInfo datetimes compare wall time across DST folds.
            try:
                same_batch = (marked_at.astimezone(timezone.utc) ==
                              self._latest_advance_at.astimezone(timezone.utc))
            except (OverflowError, ValueError) as exc:
                raise ValueError("UNVERIFIED_OR_STALE_MARK") from exc
            if not same_batch:
                raise ValueError("UNVERIFIED_OR_STALE_MARK")
        return sum(qty * self._marks[sym]
                   for sym, (qty, _cost) in self._positions.items() if qty)

    def account_snapshot(self) -> BrokerAccountSnapshot:
        # A risk-facing mark must not inherit a caller's Decimal precision:
        # rounding $98,002 to $98,000 can falsely engage the 2% loss halt.
        # The snapshot itself never mutates venue state.
        try:
            with localcontext(_venue_arithmetic_context(exact=True)):
                marked = self._mark_value()
                equity = self._cash + marked
                available = self._cash - self._reserved
                day_pnl = equity - self._session_open_equity
        except DecimalException as exc:
            raise ValueError("INEXACT_PAPER_ACCOUNT") from exc
        return BrokerAccountSnapshot(
            mode="paper", equity=equity,
            session_open_equity=self._session_open_equity,
            cash=self._cash, reserved_cash=self._reserved,
            available_cash=available, day_pnl=day_pnl)

    def require_fresh_mark(self, symbol: str, *, at, max_age_seconds=5):
        """Require an asserted paper mark known at decision time, never fallback.

        Caller-supplied marks are NOT vendor authenticated; this only prevents
        stale, missing, future or different-batch marks being used for exits.
        """
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or not _aware(at) or type(max_age_seconds) is not int
                or not 0 <= max_age_seconds <= 5):
            raise ValueError("INVALID_MARK_QUERY")
        marked_at = self._mark_times.get(symbol)
        if marked_at is None or self._latest_advance_at is None:
            raise ValueError("UNVERIFIED_OR_STALE_MARK")
        # The same ZoneInfo wall-clock time in separate DST folds compares
        # equal in Python. Batch identity and freshness both use UTC.
        try:
            marked_utc = marked_at.astimezone(timezone.utc)
            latest_utc = self._latest_advance_at.astimezone(timezone.utc)
            decision_utc = at.astimezone(timezone.utc)
        except (OverflowError, ValueError) as exc:
            raise ValueError("UNVERIFIED_OR_STALE_MARK") from exc
        if (marked_utc != latest_utc or marked_utc > decision_utc
                or (decision_utc - marked_utc).total_seconds() > max_age_seconds):
            raise ValueError("UNVERIFIED_OR_STALE_MARK")
        return self._marks[symbol]

    def positions(self) -> tuple[BrokerPosition, ...]:
        return tuple(BrokerPosition(sym, qty, _cent_average(cost, qty))
                     for sym, (qty, cost) in sorted(self._positions.items())
                     if qty)

    def open_orders(self) -> tuple[BrokerOrderView, ...]:
        return tuple(self._orders[ident].view() for ident in self._sequence
                     if self._orders[ident].status in ("ACCEPTED", "PARTIALLY_FILLED"))

    def order_status(self, broker_order_id: str) -> BrokerOrderView | None:
        order = self._orders.get(broker_order_id)
        return order.view() if order else None

    def order_by_client(self, client_order_id: str) -> BrokerOrderView | None:
        """Lookup by client idempotency key; supports lost-ack recovery."""
        broker_id = self._by_client.get(client_order_id)
        return self._orders[broker_id].view() if broker_id else None

    def fills(self, broker_order_id: str) -> tuple[FillEvent, ...]:
        return tuple(self._events.get(broker_order_id, ()))

    # ---- order entry / cancel -------------------------------------------

    def dispatch(self, req: DispatchRequest, *,
                 client_order_id: str) -> DispatchAck:
        """Accept an intent to work at the paper venue or reject it.

        Malformed input fails closed with ValueError; venue-level rejections
        (buying power, shares, client-id conflict) return accepted=False.
        """
        if (not isinstance(req, DispatchRequest)
                or not isinstance(req.symbol, str) or not _SYMBOL.fullmatch(req.symbol)
                or req.side not in SIDES or type(req.qty) is not int
                or not 0 < req.qty <= 1_000_000_000
                or not _money(req.limit_price)
                or req.limit_price != _cents(req.limit_price)
                or req.time_in_force not in TIF
                or not isinstance(client_order_id, str)
                or not _ID.fullmatch(client_order_id)):
            raise ValueError("INVALID_DISPATCH")
        existing_id = self._by_client.get(client_order_id)
        if existing_id is not None:
            order = self._orders[existing_id]
            same = (order.symbol == req.symbol and order.side == req.side
                    and order.qty == req.qty and order.limit_price == req.limit_price)
            if same:
                return DispatchAck(client_order_id, existing_id, True, "DUPLICATE")
            return DispatchAck(client_order_id, None, False,
                               "CLIENT_ORDER_ID_CONFLICT")
        self._require_cash_share_bounds()
        if req.side == "SELL":
            held_qty, _ = self._position(req.symbol)
            if req.qty > held_qty - self._reserved_shares.get(req.symbol, 0):
                return DispatchAck(client_order_id, None, False,
                                   "INSUFFICIENT_SHARES")
        # Reserve each intent's worst-case cash debit at its limit, including
        # a SELL whose gross proceeds may not cover the existing fee.
        try:
            with localcontext(_venue_arithmetic_context(exact=True)):
                hold = self._cash_hold(req.side, req.qty, req.limit_price)
                available = self._cash - self._reserved
                next_reserved = self._reserved + hold
        except DecimalException as exc:
            raise ValueError("INEXACT_PAPER_RESERVATION") from exc
        if hold > available:
            return DispatchAck(client_order_id, None, False,
                               "INSUFFICIENT_CASH")
        broker_id = f"paper-{len(self._sequence) + 1:08d}"
        order = _Order(broker_id, client_order_id, req.symbol, req.side,
                       req.qty, req.limit_price)
        self._orders[broker_id] = order
        self._by_client[client_order_id] = broker_id
        self._sequence.append(broker_id)
        self._reserved = next_reserved
        if req.side == "SELL":
            self._reserved_shares[req.symbol] = (
                self._reserved_shares.get(req.symbol, 0) + req.qty)
        return DispatchAck(client_order_id, broker_id, True, "ACCEPTED")

    def _cash_hold(self, side, qty, limit):
        """Called only inside the bounded exact arithmetic context."""
        if side == "BUY":
            return qty * limit + self._fee
        return max(D(0), self._fee - qty * limit)

    def _require_cash_share_bounds(self):
        if not D(0) <= self._reserved <= self._cash:
            raise ValueError("PAPER_CASH_RESERVATION_INVARIANT")
        if any(not 0 <= qty <= self._position(symbol)[0]
               for symbol, qty in self._reserved_shares.items()):
            raise ValueError("PAPER_SHARE_RESERVATION_INVARIANT")

    def _release(self, order):
        # Validate both releases before mutating either reservation.
        try:
            with localcontext(_venue_arithmetic_context(exact=True)):
                hold = self._cash_hold(order.side, order.qty, order.limit_price)
                remaining = self._reserved - hold
        except DecimalException as exc:
            raise ValueError("INEXACT_PAPER_RESERVATION") from exc
        if remaining < 0:
            raise ValueError("PAPER_RESERVATION_UNDERFLOW")
        if order.side == "SELL":
            left = self._reserved_shares.get(order.symbol, 0) - order.qty
            if left < 0:
                raise ValueError("PAPER_SHARE_RESERVATION_INVARIANT")
            if left:
                self._reserved_shares[order.symbol] = left
            else:
                self._reserved_shares.pop(order.symbol, None)
        self._reserved = remaining

    def cancel(self, broker_order_id: str) -> CancelAck:
        """Cancel a working order; terminal orders return their status."""
        if not isinstance(broker_order_id, str) or not _ID.fullmatch(broker_order_id):
            raise ValueError("INVALID_BROKER_ORDER_ID")
        order = self._orders.get(broker_order_id)
        if order is None:
            raise ValueError("UNKNOWN_BROKER_ORDER")
        if order.status != "ACCEPTED":
            return CancelAck(broker_order_id, order.status, "ALREADY_TERMINAL")
        self._release(order)
        order.status = "CANCELLED"
        return CancelAck(broker_order_id, "CANCELLED")

    def expire_session(self, *, at) -> tuple[str, ...]:
        """Expire all working orders at caller-asserted session end (DAY only)."""
        if not _aware(at):
            raise ValueError("INVALID_TIMESTAMP")
        expired = []
        for ident in self._sequence:
            order = self._orders[ident]
            if order.status == "ACCEPTED":
                self._release(order)
                order.status = "EXPIRED"
                expired.append(ident)
        return tuple(expired)

    # ---- matching ---------------------------------------------------------

    def advance(self, marks: Mapping[str, D], *, at) -> tuple[FillEvent, ...]:
        """Apply asserted-executable marks; fill working orders deterministically.

        A BUY fills completely iff mark*(1+slippage) <= limit, at that adjusted
        price; a SELL iff mark*(1-slippage) >= limit. One mark fills at most
        once per order — there are no partial fills and no queue priority.
        """
        if not _aware(at):
            raise ValueError("INVALID_TIMESTAMP")
        if not isinstance(marks, Mapping):
            raise ValueError("INVALID_MARKS")
        for symbol, price in marks.items():
            if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                    or not _money(price)):
                raise ValueError("INVALID_MARKS")
        if self._latest_advance_at is not None:
            try:
                older = (at.astimezone(timezone.utc) <
                         self._latest_advance_at.astimezone(timezone.utc))
            except (OverflowError, ValueError) as exc:
                raise ValueError("INVALID_TIMESTAMP") from exc
            if older:
                raise ValueError("NON_MONOTONIC_MARK_TIME")
        clean_marks = {symbol: _cents(price) for symbol, price in marks.items()}
        if any(price <= 0 for price in clean_marks.values()):
            raise ValueError("INVALID_MARKS")
        # The direct adapter is synchronous and single-owner. Stage every
        # mutable field touched by matching, including marks and receipts,
        # before publishing any financial effects. An exception in a later
        # order must not leave earlier fills applied without a batch receipt.
        # Immutable configuration, dispatch identities and order sequence
        # are read-only during this operation and can safely be shared.
        staged = copy(self)
        staged._positions = {sym: list(pos) for sym, pos in self._positions.items()}
        staged._reserved_shares = self._reserved_shares.copy()
        staged._orders = {ident: copy(order) for ident, order in self._orders.items()}
        staged._marks = self._marks.copy()
        staged._mark_times = self._mark_times.copy()
        staged._events = {ident: list(events) for ident, events in self._events.items()}
        try:
            staged._require_cash_share_bounds()
            events = staged._apply_advance(clean_marks, at=at)
            staged._require_cash_share_bounds()
        except DecimalException as exc:
            # Unsupported exact arithmetic cannot publish a partial batch.
            raise ValueError("INEXACT_PAPER_SETTLEMENT") from exc
        # No financial calculation or receipt construction remains here.
        # This is all-or-none for a synchronous call, not a concurrent or
        # durable transaction protocol.
        (self._cash, self._reserved, self._positions, self._reserved_shares,
         self._orders, self._marks, self._mark_times, self._latest_advance_at,
         self._events) = (
            staged._cash, staged._reserved, staged._positions,
            staged._reserved_shares, staged._orders, staged._marks,
            staged._mark_times, staged._latest_advance_at, staged._events)
        return events

    def _apply_advance(self, clean_marks, *, at):
        """Apply validated marks to disposable staged state only."""
        self._latest_advance_at = at
        self._marks.update(clean_marks)
        self._mark_times.update({symbol: at for symbol in clean_marks})
        marks = clean_marks
        # Slippage, cash settlement, cost basis and fill value are financial
        # calculations, not display values. Never inherit caller precision:
        # at prec=3, a 37bps slippage factor rounds from 1.0037 to 1.00.
        # Explicit cent quantization below intentionally rounds venue prices;
        # the whole fill sequence otherwise runs in a stable local context.
        with localcontext(_venue_arithmetic_context(exact=True)):
            buy_adjust, sell_adjust = _slippage_factors(self._slippage_bps)
            events = []
            for ident in self._sequence:
                order = self._orders[ident]
                if order.status != "ACCEPTED" or order.symbol not in marks:
                    continue
                mark = marks[order.symbol]
                if order.side == "BUY":
                    price = _adjusted_price(mark, buy_adjust)
                    if price > order.limit_price:
                        continue
                else:
                    price = _adjusted_price(mark, sell_adjust)
                    if price < order.limit_price:
                        continue
                self._release(order)
                qty, fee = order.qty, self._fee
                # Only fill-price rounding and proportional cost allocation
                # are intentional. Cash, position cost and fill value must
                # be exact or the entire staged batch is discarded.
                with localcontext(_venue_arithmetic_context(exact=True)):
                    fill_value = qty * price
                    held, cost = self._position(order.symbol)
                    if order.side == "BUY":
                        self._cash -= fill_value + fee
                        self._positions[order.symbol] = [held + qty,
                                                         cost + fill_value + fee]
                    else:
                        self._cash += fill_value - fee
                        cost -= cost if qty == held else _allocated_cost(cost, qty, held)
                        left = held - qty
                        if left:
                            self._positions[order.symbol] = [left, cost]
                        else:
                            self._positions.pop(order.symbol, None)
                    order.fill_value = fill_value
                self._require_cash_share_bounds()
                order.filled = qty
                order.status = "FILLED"
                event = FillEvent(f"{ident}-fill-1", ident, order.client_order_id,
                                  order.symbol, order.side, qty, price, fee, at)
                self._events.setdefault(ident, []).append(event)
                events.append(event)
            return tuple(events)
