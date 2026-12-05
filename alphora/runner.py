"""Offline forward-paper session runner: drives the full pipeline over bars.

For each supplied session day the runner feeds caller-asserted marks to the
venue, settles fills, rebuilds the account mark, reconciles, evaluates exits
then entries via the read-only decision layer, dispatches permitted plans
through the manager, and expires working orders at session end.

Marks are *asserted-executable* prices: the caller controls which price of a
daily bar was tradable and must not feed marks that were not knowable at
`mark_time` — the runner cannot detect lookahead bias in its inputs. Signals
(scanner classification, catalyst status, optional explicit stop) are
caller-supplied for the same reason: gap_scanner/catalysts require
vendor-attested timestamps this runner cannot establish.
"""
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal as D, DecimalException, Inexact, ROUND_FLOOR, localcontext
from itertools import islice
import re
from typing import Mapping
from zoneinfo import ZoneInfo

from .broker.base import BrokerAdapter
from .broker.manager import PaperOrderManager
from .decision import (EntryCandidate, ExitQuote, FilledPosition,
                       propose_entry, propose_exit)
from .killswitch import KillSwitch
from .orders import OrderLedger
from .reconcile import reconcile
from .reservations import OfflineReservations
from .research.backtest import Bar
from .risk import INITIAL_EQUITY, PaperAccount


_US_EASTERN = ZoneInfo("America/New_York")
# Keep caller-input identifiers aligned with paper venue and offline ledger.
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")
_CENT = D("0.01")


def _aware(value):
    return (isinstance(value, datetime) and value.tzinfo is not None
            and value.utcoffset() is not None)


def _marked_instrument_exposure(snapshot, symbol, mark):
    """Return marked holdings and conservative outstanding BUY exposure.

    A pending BUY is valued at the higher of its reserved cash (including
    fee budget) and the current mark of its unfilled shares. Otherwise a
    rising mark could understate the eventual instrument allocation while
    the original limit-price reservation stays unchanged. Acquisition cost
    is never a substitute for present exposure. Trap inexact arithmetic.
    """
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            ctx.traps[Inexact] = True
            held = sum((D(qty) * mark
                        for s, qty, _basis in snapshot.positions if s == symbol),
                       D(0))
            # Preserve the greater reserved/marked exposure for EACH
            # working order. max(sum(reserves), sum(marked)) is insufficient
            # when some limits are above the mark and others below it: that
            # calculation can net opposite deviations and understate risk.
            # Reserved amounts may include fee budgets and remain a floor.
            pending = sum(
                (max(value, D(qty) * mark)
                 for _ident, s, qty, value in snapshot.pending
                 if s == symbol), D(0))
    except (DecimalException, TypeError, OverflowError) as exc:
        raise ValueError("INEXACT_PAPER_EXPOSURE") from exc
    return held, pending


@dataclass(frozen=True)
class SessionSignal:
    scanner_classification: str           # must be "WATCHLIST" to be eligible
    catalyst_status: str                  # must be "VERIFIED" to be eligible
    stop_price: D | None = None           # explicit stop, else mark*(1-stop_fraction)


@dataclass(frozen=True)
class SessionDay:
    """One trading day: its mark timestamp, per-symbol bars, and signals."""
    day: str                              # YYYY-MM-DD
    mark_time: datetime                   # aware; when marks were executable
    bars: Mapping[str, Bar]
    signals: Mapping[str, SessionSignal]


@dataclass(frozen=True)
class DayReport:
    day: str
    equity: D
    cash: D
    positions: tuple
    open_orders: int
    actions: tuple[str, ...]
    recon_status: str
    halted: bool


@dataclass(frozen=True)
class RunReport:
    days: tuple[DayReport, ...]
    final_equity: D
    halted: bool


class PaperSessionRunner:
    """Drives propose_* -> execute_* -> advance -> sync -> expire -> report.

    The runner owns no strategy: entries only fire for signals the caller
    classified WATCHLIST/VERIFIED, and exits only via the decision layer's
    protective-stop / take-profit rules. `mark_price` selects which bar field
    is asserted executable ("open" or "close").
    """

    def __init__(self, *, book: OfflineReservations, ledger: OrderLedger,
                 adapter: BrokerAdapter, switch: KillSwitch | None = None,
                 take_profit_pct: D = D("5"), stop_fraction: D = D("0.04"),
                 fee_budget: D = D(0), mark_price: str = "close"):
        if mark_price not in ("open", "close"):
            raise ValueError("INVALID_MARK_POLICY")
        for value in (take_profit_pct, stop_fraction, fee_budget):
            if not isinstance(value, D) or not value.is_finite() or value < 0:
                raise ValueError("INVALID_RUNNER_CONFIG")
        self._mgr = PaperOrderManager(book=book, ledger=ledger,
                                      adapter=adapter, killswitch=switch)
        self._book = book
        self._ledger = ledger
        self._adapter = adapter
        self._tp = take_profit_pct
        self._stop_frac = stop_fraction
        self._fee = fee_budget
        self._mark = mark_price
        self._versions = {}
        self._last_day = None
        # A prior crash in reconciliation (or durably observed FATAL) must
        # remain a BUY veto after a cold restart. Already ACKed fills may
        # still settle while the quarantine is active.
        self._fatal_recon_seen = book.reconciliation_guarded()

    def _marks(self, day: SessionDay):
        return {sym: getattr(bar, self._mark)
                for sym, bar in day.bars.items()}

    def _account(self, snap, marks):
        held = {sym for sym, qty, _cost in snap.positions if qty}
        if not held.issubset(marks):
            raise ValueError("UNVERIFIED_OR_STALE_MARK")
        # Marked equity is a financial risk boundary, not a presentation
        # calculation. Ambient Decimal precision must not round a near-2%
        # loss into (or away from) the one-way daily shutdown threshold.
        try:
            with localcontext() as ctx:
                ctx.prec = 50
                ctx.traps[Inexact] = True
                marked = sum((qty * marks[sym]
                              for sym, qty, _cost in snap.positions), D(0))
                equity = snap.cash + marked
                day_pnl = equity - snap.session_open_equity
        except DecimalException as exc:
            raise ValueError("INEXACT_PAPER_ACCOUNT") from exc
        return PaperAccount(equity, snap.session_open_equity, snap.cash,
                            day_pnl, snap.session_id)

    def _reconcile_observed(self, *, at, loss_marks, settle=None):
        """Quarantine dispatch before inspection; persist FATAL immediately.

        A CHECKING guard survives interruption at any point before a verdict.
        A FATAL guard is irreversible by later CLEAN certificates. We do not
        set book_meta.halted until already-ACKed fills finish settling, but the
        guard makes snapshot().halted true to veto every new BUY meanwhile.

        Optional settlement runs under the same durable guard: an advance,
        sync or expiration refusal (or process death) cannot skip the later
        loss observation and leave a CLEAR book available for new BUYs.
        Every CLEAN check observes the supplied mark before releasing CHECKING.
        WARN cannot attest settled cash/holdings: persist a one-way BUY veto
        instead of treating an unreconciled mark as a loss receipt. Accepted
        fills and later CLEAN reduce-only exits can still settle. This is
        conservative single-session containment, not cross-domain atomicity.
        """
        token = self._book.begin_reconciliation()
        if token is None:
            # A prior crash or another active runner owns the check: do not
            # infer that a fresh CLEAN certificate can lift its safety stop.
            self._fatal_recon_seen = True
        try:
            # A runner that did not acquire the guard may inspect state,
            # but must not advance or expire the venue under another owner's
            # CHECKING token or under a latched FATAL verdict. Explicit
            # supervised receipt recovery is a separate manager operation.
            if (settle is not None and token is not None
                    and not self._fatal_recon_seen):
                settle()
            certificate = reconcile(self._book, self._ledger, self._adapter, at=at)
            # Even a locally latched runner may reacquire after another
            # owner clears CHECKING. Never skip the loss observation merely
            # because automatic settlement is prohibited.
            if token is not None:
                if certificate.status == "CLEAN":
                    account = self._account(self._book.snapshot(), loss_marks)
                    self._book.observe_daily_loss(account, reconciled=True)
                elif certificate.status == "WARN":
                    # In-flight fills or cash drift can make the local mark
                    # unreliable. Do not label it reconciled. Persist the
                    # conservative veto BEFORE releasing the temporary guard.
                    self._book.halt()
                elif certificate.status != "FATAL":
                    raise ValueError("INVALID_RECONCILIATION_STATUS")
        except BaseException:
            # Leave the persisted CHECKING token unresolved on any exception.
            self._fatal_recon_seen = True
            raise
        # If a locally quarantined runner regained ownership, retain that
        # veto durably rather than publishing CLEAR on its behalf. A
        # nonowner CLEAN observation must never alter another owner's token.
        guarded = self._book.finish_reconciliation(
            token, fatal=(certificate.status == "FATAL"
                          or (token is not None and self._fatal_recon_seen)))
        if guarded:
            self._fatal_recon_seen = True
        return certificate

    def _advance_actions(self, actions, marks, *, at, expire=False):
        """Settle accepted paper orders; called while reconciliation is guarded."""
        # A permanent halt currently forbids new BUY receipts in the
        # book. Do not let mark advancement create an unaccountable receipt.
        # Preserve accepted holds and existing receipts for explicit recovery;
        # never infer cancellation. Runner containment, not all-writer fencing.
        if self._book.terminal_halted():
            pending_ids = {ident for ident, _sym, _qty, _value
                           in self._book.snapshot().pending}
            linked_buy = any(order.side == "BUY" and (
                order.client_order_id in pending_ids or
                order.status in ("SENT", "ACKED", "PARTIALLY_FILLED", "CANCEL_PENDING"))
                for order in self._ledger.orders())
            if linked_buy or any(order.side == "BUY"
                                 for order in self._adapter.open_orders()):
                raise RuntimeError("HALTED_BUY_SETTLEMENT_REQUIRES_RECOVERY")
        actions.extend(f"FILL:{e.broker_order_id}"
                       for e in self._mgr.advance(marks, at=at))
        self._mgr.sync(now=at)
        if expire:
            for broker_id in self._mgr.expire_session(at=at):
                actions.append(f"EXPIRED:{broker_id}")

    def _stop_of(self, symbol):
        for order in sorted(self._ledger.orders(),
                            key=lambda o: o.created_at, reverse=True):
            if order.symbol == symbol and order.side == "BUY" \
                    and order.stop_price is not None and order.filled:
                return order.stop_price
        return None

    def run(self, days) -> RunReport:
        # The current book pins the 2% loss baseline to the original $100k.
        # There is no durable, independently reconciled per-session rollover.
        # Preflight the *whole batch* before processing any fills or intents,
        # so an invalid second day cannot leave a partial first-day mutation.
        # Materialize no more than two elements, even for an unbounded
        # iterable. Two inputs are enough to reject a multi-day batch.
        days = tuple(islice(days, 2))
        if not days:
            # Without a verified mark, an empty replay must not claim the
            # original $100k is the account's current equity.
            raise ValueError("MISSING_SESSION_MARK")
        if len(days) > 1:
            raise ValueError("SESSION_ROLLOVER_UNSUPPORTED")
        if isinstance(days[0], SessionDay):
            if days[0].day != self._book.snapshot().session_id:
                raise ValueError("SESSION_ROLLOVER_UNSUPPORTED")
        reports = []
        for day in days:
            if (not isinstance(day, SessionDay) or not _aware(day.mark_time)
                    or day.mark_time.astimezone(_US_EASTERN).date().isoformat() != day.day
                    or (self._last_day is not None
                        and day.day <= self._last_day)):
                raise ValueError("INVALID_SESSION_DAY")
            # A present SessionDay with no executable prices is not a verified
            # current-session mark. It must not mint an unchanged $100k equity
            # report; malformed mark containers must also fail before mutation.
            if not isinstance(day.bars, Mapping):
                raise ValueError("INVALID_MARKS")
            if not day.bars:
                raise ValueError("MISSING_SESSION_MARK")
            marks = self._marks(day)
            # Missing held-position marks cannot be replaced by cost basis.
            held = {sym for sym, qty, _cost in self._book.snapshot().positions
                    if qty}
            if not held.issubset(marks):
                raise ValueError("UNVERIFIED_OR_STALE_MARK")
            for bar in day.bars.values():
                if bar.day.isoformat() != day.day:
                    raise ValueError("INVALID_SESSION_DAY")
            # The paper venue quantizes every mark to cents, but account
            # reporting formerly valued holdings using the unrounded mark.
            # Reject fractional-cent prices *before* venue/book mutations;
            # never allow the venue's loss observation and runner equity
            # report to disagree about the same asserted mark.
            for sym, price in marks.items():
                if type(sym) is not str or not _SYMBOL.fullmatch(sym):
                    raise ValueError("INVALID_MARKS")
                if not isinstance(price, D) or not price.is_finite() or price <= 0:
                    raise ValueError("INVALID_MARKS")
                try:
                    with localcontext() as ctx:
                        ctx.prec = 50  # same maximum precision as paper venue
                        if price != price.quantize(D("0.01")):
                            raise ValueError("INEXACT_PAPER_MARK")
                except DecimalException as exc:
                    raise ValueError("INEXACT_PAPER_MARK") from exc
            # Validate caller-provided signals before advance()/sync() can
            # settle existing intents or change durable paper state. An
            # explicit invalid stop must not silently become the default via
            # "signal.stop_price or ...".
            if not isinstance(day.signals, Mapping):
                raise ValueError("INVALID_SESSION_SIGNAL")
            executable_stops = {}
            for sym, signal in day.signals.items():
                if (type(sym) is not str or not _SYMBOL.fullmatch(sym)
                        or not isinstance(signal, SessionSignal)
                        or type(signal.scanner_classification) is not str
                        or type(signal.catalyst_status) is not str):
                    raise ValueError("INVALID_SESSION_SIGNAL")
                if signal.stop_price is not None and (
                        type(signal.stop_price) is not D
                        or not signal.stop_price.is_finite()
                        or signal.stop_price <= 0
                        or (sym in marks and signal.stop_price >= marks[sym])):
                    raise ValueError("INVALID_SESSION_SIGNAL")
                if (sym not in marks
                        or signal.scanner_classification != "WATCHLIST"
                        or signal.catalyst_status != "VERIFIED"):
                    continue
                # Paper marks and simulated fills are cent-priced. A
                # fractional-cent stop would understate executable loss,
                # especially for very low-priced shares. For an implicit
                # stop, floor to the next lower tick BEFORE sizing risk.
                # Explicit stops must already be exact executable ticks.
                try:
                    with localcontext() as ctx:
                        ctx.prec = 50
                        ctx.traps[Inexact] = True
                        if signal.stop_price is None:
                            requested = marks[sym] * (D(1) - self._stop_frac)
                            ctx.traps[Inexact] = False
                            stop = requested.quantize(_CENT, rounding=ROUND_FLOOR)
                        else:
                            ctx.traps[Inexact] = False
                            stop = signal.stop_price.quantize(_CENT)
                            if stop != signal.stop_price:
                                raise ValueError("INEXACT_PAPER_STOP")
                except DecimalException as exc:
                    raise ValueError("UNREPRESENTABLE_PAPER_STOP") from exc
                if stop <= 0 or stop >= marks[sym]:
                    raise ValueError("UNREPRESENTABLE_PAPER_STOP")
                executable_stops[sym] = stop
            self._last_day = day.day
            now = day.mark_time
            # An interrupted/restarted session may have book/ledger state
            # that the simulated venue cannot recover. Inspect that state
            # BEFORE advancing venue marks or fills, or an unknown venue
            # order might execute before its FATAL divergence is detected.
            startup_recon = self._reconcile_observed(at=now, loss_marks=marks)
            if self._fatal_recon_seen or startup_recon.status == "FATAL":
                # Quarantine, but do NOT set book_meta.halted here: previously
                # ACKed fills still require an operator-supervised settlement
                # path. The durable FATAL/CHECKING guard already blocks BUYs.
                state = self._book.snapshot()
                account = self._account(state, marks)
                reports.append(DayReport(
                    day.day, account.equity, state.cash, state.positions,
                    len(self._ledger.open_orders()),
                    tuple(f"ENTRY_VETO:{sym}:FATAL_RECONCILIATION"
                          for sym in sorted(day.signals) if sym in marks),
                    "FATAL", True))
                continue
            actions = []
            recon = self._reconcile_observed(
                at=now, settle=lambda: self._advance_actions(actions, marks, at=now),
                loss_marks=marks)
            snap = self._book.snapshot()
            account = self._account(snap, marks)
            # Exits first: they free shares and cash for same-day re-entry.
            for sym, qty, cost in snap.positions:
                if sym not in marks:
                    continue
                self._versions[sym] = self._versions.get(sym, 0) + 1
                pending = sum((max(0, order.qty - order.filled)
                               for order in self._ledger.open_orders()
                               if order.side == "SELL" and order.symbol == sym), 0)
                plan = propose_exit(
                    FilledPosition(sym, sym, D(qty), cost / qty,
                                   self._stop_of(sym) or D(0),
                                   self._versions[sym], D(pending)),
                    ExitQuote(sym, marks[sym], marks[sym], now, True),
                    as_of=now, take_profit_pct=self._tp)
                if plan.action != "PROPOSE_PAPER_SELL":
                    continue
                # The stop is the trigger, not the limit: a protective exit
                # accepts the current asserted-executable mark.
                try:
                    # A previous exit can mutate the venue, ledger and book.
                    # Refresh the certificate before each distinct SELL dispatch.
                    recon = self._reconcile_observed(at=now, loss_marks=marks)
                    # A CLEAN reconciliation result is not a dispatch grant
                    # after this runner loses guard ownership or observes FATAL.
                    # The loss halt alone still permits a protective exit.
                    if self._fatal_recon_seen or self._book.reconciliation_guarded():
                        raise ValueError("FATAL_RECONCILIATION")
                    view = self._mgr.execute_exit(
                        plan, symbol=sym, limit_price=marks[sym],
                        recon=recon, fee_budget=self._fee, now=now)
                    actions.append(f"EXIT:{sym}:{view.status}")
                except ValueError as exc:
                    actions.append(f"EXIT_VETO:{sym}:{exc}")
            # Settle this day's exit fills and account for fees before
            # releasing the reconciliation guard. Reduce-only settlement
            # remains allowed even if the earlier mark already armed a halt.
            # A pre-exit certificate cannot attest the post-exit state.
            # Guard settlement itself, not only the subsequent inspection.
            recon = self._reconcile_observed(
                at=now, settle=lambda: self._advance_actions(actions, marks, at=now),
                loss_marks=marks)
            # CLEAN observed the mark under the guard; WARN persisted a
            # conservative BUY veto. Never certify a non-CLEAN local mark.
            snap = self._book.snapshot()
            account = self._account(snap, marks)
            # Entries: only signals the caller marked eligible.
            for sym, signal in sorted(day.signals.items()):
                if sym not in marks:
                    continue
                snap = self._book.snapshot()
                if self._fatal_recon_seen:
                    actions.append(f"ENTRY_VETO:{sym}:FATAL_RECONCILIATION")
                    break
                if snap.halted:
                    actions.append(f"ENTRY_VETO:{sym}:PAPER_BOOK_HALTED")
                    break
                try:
                    held, pending = _marked_instrument_exposure(
                        snap, sym, marks[sym])
                except ValueError as exc:
                    # A rounded or unrepresentable marked/pending exposure
                    # cannot authorize this or any later same-session BUY.
                    actions.append(f"ENTRY_VETO:{sym}:{exc}")
                    break
                stop = executable_stops.get(sym, D(0))
                plan = propose_entry(
                    account,
                    EntryCandidate(sym, marks[sym], stop, now,
                                   signal.scanner_classification,
                                   signal.catalyst_status, marks[sym], sym,
                                   True, held, pending),
                    as_of=now, expected_session_id=snap.session_id,
                    reserved_cash=snap.reserved_cash, reconciled=True)
                if not plan.permitted:
                    actions.append(f"ENTRY_SKIP:{sym}:{plan.reason}")
                    continue
                try:
                    # A previous BUY may have changed cash, reserved cash or
                    # open orders. A fresh certificate is required for *each*
                    # attempted dispatch, not merely once per daily mark.
                    recon = self._reconcile_observed(at=now, loss_marks=marks)
                    view = self._mgr.execute_entry(
                        plan, self._account(snap, marks), recon=recon,
                        fee_budget=self._fee, now=now, reconciled=True)
                    actions.append(f"ENTRY:{sym}:{view.status}")
                except ValueError as exc:
                    actions.append(f"ENTRY_VETO:{sym}:{exc}")
            # Orders dispatched today meet the same asserted-executable mark;
            # a limit at the mark fills same-day, then leftovers expire EOD.
            # Guard the entire settlement and expiration before producing
            # the final certificate; a refusal must not reopen dispatch.
            final_recon = self._reconcile_observed(
                at=now, settle=lambda: self._advance_actions(
                    actions, marks, at=now, expire=True), loss_marks=marks)
            # Entries may fill after the first observation (with simulated
            # fees). Value terminal cash/holdings at verified session marks.
            final = self._book.snapshot()
            settled_account = self._account(final, marks)
            if final_recon.status != "CLEAN" or self._fatal_recon_seen:
                # A FATAL encountered earlier is not cleared merely because
                # the venue auto-expired its unknown order. Settle already
                # accepted fills first; then durably latch the one-way pause.
                self._book.halt()
            final = self._book.snapshot()
            reports.append(DayReport(
                day.day, settled_account.equity, final.cash, final.positions,
                len(self._ledger.open_orders()), tuple(actions),
                "FATAL" if self._fatal_recon_seen else final_recon.status,
                final.halted))
        return RunReport(tuple(reports),
                         reports[-1].equity if reports else INITIAL_EQUITY,
                         bool(reports and reports[-1].halted))
