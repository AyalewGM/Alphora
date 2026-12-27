"""Orchestrates paper intents: reservation -> ledger -> risk gate -> dispatch.

This is the only component that touches all three stores (OfflineReservations
cash book, OrderLedger, BrokerAdapter venue). It never originates a decision:
entry/exit plans come from decision.py, cash is held atomically by the book,
the order lifecycle is journaled by the ledger, and `validate_buy` is re-run
immediately before every dispatch — the risk gate stays physically in the
order path.

Paper-only: construction rejects any adapter whose mode is not "paper".
Crash recovery is `sync()`: it is idempotent and resolves positive lost
acknowledgment evidence. A missing SENT order is ambiguous: dispatch may
still be in flight or the local venue may have lost its history. Ledger and book fills are recorded in two
separate databases; a crash between them leaves the ledger ahead, which the
next idempotent sync heals — divergence beyond that is reconciliation's job.
"""
import re
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D, DecimalException, localcontext

from ..decision import (EntryPlan, ExitPlan, MAX_QUOTE_AGE_SECONDS,
                        verified_entry_observation)
from ..orders import OrderLedger
from ..reconcile import Reconciliation
from ..reservations import OfflineReservations
from ..risk import PaperAccount, validate_buy
from .base import (BrokerAdapter, BrokerOrderView, DispatchAck, DispatchRequest,
                   FillEvent, VENUE_STATUSES)
from .paper import PaperBrokerAdapter, _venue_arithmetic_context

MAX_RECON_AGE_SECONDS = 120
_RECEIPT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


def _aware(value):
    return (isinstance(value, datetime) and value.tzinfo is not None
            and value.utcoffset() is not None)


def _money(value):
    return isinstance(value, D) and value.is_finite() and value > 0


def _cent_price(value):
    """Require exactly representable cent ticks before any durable intent.

    The venue only dispatches cent-priced limits. A subcent stop is also
    incompatible with the venue's executable marks and understates risk.
    """
    if not _money(value):
        return False
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            return value == value.quantize(D("0.01"))
    except DecimalException:
        return False


class VenueInspectionGuardPersistenceError(RuntimeError):
    """Venue inspection failed and durable quarantine could not be confirmed."""

    def __init__(self, read_error, persistence_error):
        super().__init__("VENUE_INSPECTION_GUARD_PERSISTENCE_FAILED")
        self.read_error = read_error
        self.persistence_error = persistence_error


class LocalCancellationReceiptGuardPersistenceError(RuntimeError):
    """Local cancellation receipt read and durable guard publication failed."""

    def __init__(self, read_error, persistence_error):
        super().__init__("LOCAL_CANCEL_RECEIPT_GUARD_PERSISTENCE_FAILED")
        self.read_error = read_error
        self.persistence_error = persistence_error


class BuySettlementGuardPersistenceError(RuntimeError):
    """Accepted BUY could not settle and quarantine publication failed."""

    def __init__(self, settlement_error, persistence_error):
        super().__init__("BUY_SETTLEMENT_GUARD_PERSISTENCE_FAILED")
        self.settlement_error = settlement_error
        self.persistence_error = persistence_error


class PaperOrderManager:
    """Drives paper order intents through book, ledger and venue."""

    def __init__(self, *, book: OfflineReservations, ledger: OrderLedger,
                 adapter: BrokerAdapter, killswitch=None):
        if getattr(adapter, "mode", None) != "paper":
            raise ValueError("REAL_TRADING_DISABLED")
        if not isinstance(book, OfflineReservations) or not isinstance(ledger, OrderLedger):
            raise ValueError("INVALID_MANAGER_COMPONENTS")
        if ledger.session_id != book.snapshot().session_id:
            raise ValueError("SESSION_MISMATCH")
        self._book = book
        self._ledger = ledger
        self._adapter = adapter
        self._switch = killswitch

    def _require_clean_recon(self, recon, now, max_age_seconds):
        """Dispatch needs a fresh, non-FATAL Reconciliation — not a bare bool.

        FATAL certificates and LOST_ACK block every dispatch here. Entries and
        exits additionally require CLEAN (see execute_entry/execute_exit);
        the remedy for WARN is sync(), which requires no certificate.
        """
        if (type(max_age_seconds) is not int
                or not 0 <= max_age_seconds <= MAX_RECON_AGE_SECONDS):
            raise ValueError("INVALID_FRESHNESS_POLICY")
        if (not isinstance(recon, Reconciliation)
                or recon.session_id != self._ledger.session_id
                or not _aware(now) or not _aware(recon.checked_at)):
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        # Same-ZoneInfo comparisons ignore fold and use wall time. Reject
        # stale or future certificates using absolute instants instead.
        try:
            now_utc = now.astimezone(timezone.utc)
            checked_utc = recon.checked_at.astimezone(timezone.utc)
        except (OverflowError, ValueError) as exc:
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION") from exc
        if (checked_utc > now_utc
                or (now_utc - checked_utc).total_seconds() > max_age_seconds):
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        if (recon.status == "FATAL" or
                any(d.kind == "LOST_ACK" for d in recon.diffs)):
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        # Certificates are snapshots. A persisted SENT is unresolved even
        # when the supplied certificate predates it. Block before reserving
        # or journaling, including on same-intent retry after restart.
        if any(order.status == "SENT"
               for order in self._ledger.pending_reconcile()):
            raise ValueError("UNRESOLVED_DISPATCH")

    def _assert_dispatchable(self, *, reduce_only=False):
        if self._switch is not None:
            # A manual kill is stronger than the 2% loss halt.
            if self._switch.file_engaged():
                raise ValueError("KILL_SWITCH_ENGAGED:HALT_FILE")
            if not reduce_only:
                self._switch.assert_clear()
        self._book._require_legacy_dispatch_namespace()
        if self._book.snapshot().halted and not reduce_only:
            raise ValueError("PAPER_BOOK_HALTED")

    # ---- order entry -----------------------------------------------------

    def execute_entry(self, plan: EntryPlan, account: PaperAccount, *,
                      recon, fee_budget=D(0), now, reconciled=False,
                      max_recon_age_seconds=MAX_RECON_AGE_SECONDS,
                      expected_snapshot=None):
        """Reserve cash, journal, risk-check and dispatch a BUY intent.

        Idempotent across crashes: the same permitted plan always resumes the
        same reservation, ledger record and venue order via the intent key.
        A locally rejected or halted plan never reaches the venue.
        """
        if (reconciled is not True or not isinstance(plan, EntryPlan)
                or plan.permitted is not True or plan.proposal is None
                or not isinstance(plan.intent_key, str)):
            raise ValueError("INVALID_OR_UNPERMITTED_PLAN")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        self._require_clean_recon(recon, now, max_recon_age_seconds)
        # A risk-adding BUY needs a CLEAN certificate. The only permitted
        # discrepancy on idempotent retry is this plan's own never-sent
        # intent/reservation, which must retain its exact intent key.
        own = {("UNDELIVERED_INTENT", plan.intent_key),
               ("UNLINKED_RESERVATION", plan.intent_key)}
        if (recon.status not in ("CLEAN", "WARN")
                or any((d.kind, d.detail) not in own for d in recon.diffs)):
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        self._assert_dispatchable()
        proposal = plan.proposal
        # Direct manager callers must satisfy the same executable-tick
        # contract as PaperSessionRunner. Otherwise a subcent entry limit
        # reserves book cash and journals an intent *before* the venue
        # rejects dispatch; a subcent protective stop understates exposure.
        if not _cent_price(proposal.price):
            raise ValueError("INEXACT_PAPER_PRICE")
        if not _cent_price(proposal.stop_price):
            raise ValueError("INEXACT_PAPER_STOP")
        if not proposal.quantity == proposal.quantity.to_integral_value():
            raise ValueError("INVALID_QUANTITY")
        # Before any durable intent, reject a supplied observation that is
        # inconsistent with the historical raw key. Legacy plans stay on
        # the conservative path; this step does not loosen book deduplication.
        observation = verified_entry_observation(
            plan, expected_session_id=self._ledger.session_id)
        # Bound witnessed new exposure at the supplied simulation instant.
        # Already acknowledged/terminal intents do not dispatch in _send.
        # An uncertain SENT order must reconcile instead of stale redispatch.
        # Legacy/manual plans retain the existing conservative path.
        if observation is not None:
            existing = self._ledger.get(plan.intent_key)
            if existing is None or existing.status in ("CREATED", "SENT"):
                try:
                    age = now.astimezone(timezone.utc) - observation
                except (OverflowError, ValueError) as exc:
                    raise ValueError("STALE_OR_FUTURE_DATA") from exc
                if not 0 <= age.total_seconds() <= MAX_QUOTE_AGE_SECONDS:
                    raise ValueError("STALE_OR_FUTURE_DATA")
        snap0 = self._book.snapshot()
        if snap0.halted:
            raise ValueError("PAPER_BOOK_HALTED")
        if expected_snapshot is not None and snap0 != expected_snapshot:
            raise ValueError("STALE_RECONCILED_BOOK_SNAPSHOT")
        # Atomic cash hold with the book's own risk recheck; vetoes propagate
        # before any ledger record exists. Idempotent retry is a no-op.
        reserved_snapshot = self._book.reserve_buy(
            plan.intent_key, account, proposal, fee_budget=fee_budget,
            reconciled=True, expected_snapshot=expected_snapshot)
        view = self._ledger.create(
            plan.intent_key, symbol=proposal.symbol, side="BUY",
            qty=int(proposal.quantity), limit_price=proposal.price,
            stop_price=proposal.stop_price, now=now)
        # TOCTOU guard: re-run the risk gate against cash net of *other*
        # reservations — this order's own hold must not count against itself
        # (on an idempotent retry it is already inside snap0's pending holds).
        other_reserved = sum((value for ident, _sym, _qty, value
                              in snap0.pending if ident != plan.intent_key), D(0))
        guard = validate_buy(replace(account, cash=snap0.cash - other_reserved),
                             proposal, expected_session_id=snap0.session_id)
        if not guard.permitted:
            self._settle_local_reject(view, f"RISK_VETO:{guard.reason}", now)
            raise ValueError(f"RISK_VETO:{guard.reason}")
        if self._book.snapshot().halted:
            self._settle_local_reject(view, "PAPER_BOOK_HALTED", now)
            raise ValueError("PAPER_BOOK_HALTED")
        return self._send(view, now=now,
                          reserved_snapshot=reserved_snapshot)

    # ---- order exit --------------------------------------------------------

    def _require_legacy_sell_accountable(self, qty, limit_price):
        """Contain new SELLs the legacy book cannot represent.

        The venue supports a cash hold for a potential fee deficit, but this
        manager's book and reconciliation do not. Never create a new such
        liability on the legacy path. This is not a fee-policy change or a
        recovery veto: already incurred evidence must still be reconciled.
        The durable owner must replace this containment before admission.
        """
        if not isinstance(self._adapter, PaperBrokerAdapter):
            raise ValueError("UNSUPPORTED_OFFLINE_ADAPTER")
        try:
            with localcontext(_venue_arithmetic_context(exact=True)):
                hold = self._adapter._cash_hold("SELL", qty, limit_price)
        except DecimalException as exc:
            raise ValueError("INEXACT_PAPER_RESERVATION") from exc
        if hold != 0:
            raise ValueError("SELL_FEE_HOLD_REQUIRES_DURABLE_OWNER")

    def execute_exit(self, plan: ExitPlan, *, symbol, limit_price, recon,
                     fee_budget=D(0), now,
                     max_recon_age_seconds=MAX_RECON_AGE_SECONDS):
        """Dispatch a verified reduce-only synthetic SELL.

        Merged #30 is the sole position/cash ledger; its recorded synthetic
        SELL receipt is authoritative. No competing sell reservation ledger.
        A daily-loss book halt allows reduce-only exits; a manual file halt
        blocks all orders. The venue reserves shares against overcommit.
        """
        if (not isinstance(plan, ExitPlan)
                or plan.action != "PROPOSE_PAPER_SELL"
                or not isinstance(plan.intent_key, str)
                or not isinstance(symbol, str) or plan.symbol != symbol
                or not _money(limit_price)
                or not (isinstance(plan.quantity, D)
                        and plan.quantity == plan.quantity.to_integral_value()
                        and plan.quantity > 0)):
            raise ValueError("INVALID_OR_UNACTIONABLE_PLAN")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        # A noncent exit limit would also be rejected by the paper venue
        # after the ledger has already been mutated to SENT.
        if not _cent_price(limit_price):
            raise ValueError("INEXACT_PAPER_PRICE")
        self._require_clean_recon(recon, now, max_recon_age_seconds)
        if recon.status != "CLEAN":
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        self._assert_dispatchable(reduce_only=True)
        qty = int(plan.quantity)
        snap = self._book.snapshot()
        if snap.pending:
            raise ValueError("PENDING_BUY_RECONCILIATION")
        held = next((shares for name, shares, _cost in snap.positions
                     if name == symbol), 0)
        working = sum(max(0, order.qty - order.filled)
                      for order in self._ledger.open_orders()
                      if order.side == "SELL" and order.symbol == symbol
                      and order.client_order_id != plan.intent_key)
        if qty > held - working:
            raise ValueError("INSUFFICIENT_POSITION")
        # The paper venue must attest that the held ticker was marked in the
        # latest batch within five seconds. No cost-basis or stale quote exit.
        checker = getattr(self._adapter, "require_fresh_mark", None)
        if not callable(checker):
            raise ValueError("UNVERIFIED_OR_STALE_MARK")
        checker(symbol, at=now)
        existing = self._ledger.get(plan.intent_key)
        if existing is None or existing.status == "CREATED":
            self._require_legacy_sell_accountable(qty, limit_price)
        # The dispatch fence alone is too late for an already guarded book:
        # creation of a fresh SELL intent is itself a durable ledger mutation.
        # Serialize that mutation with legacy guard writers, and reject a
        # changed book snapshot without opening a nested book transaction.
        with self._book.local_new_sell_intent_fence():
            self._assert_dispatchable(reduce_only=True)
            if self._book.snapshot() != snap:
                raise ValueError("STALE_RECONCILED_BOOK_SNAPSHOT")
            self._require_clean_recon(recon, now, max_recon_age_seconds)
            view = self._ledger.create(
                plan.intent_key, symbol=symbol, side="SELL", qty=qty,
                limit_price=limit_price, stop_price=None, now=now)
        self._assert_dispatchable(reduce_only=True)
        return self._send(view, now=now)

    # ---- shared send path --------------------------------------------------

    def _send(self, view, *, now, reserved_snapshot=None):
        """Fence local admission before claiming SENT; recover only by evidence.

        The book writer protects the post-reservation snapshot and quarantine
        through the ledger claim and synchronous local venue dispatch. This
        is not a cross-store atomic commit or an ABA-safe receipt.
        """
        if view.status == "SENT":
            raise ValueError("UNRESOLVED_DISPATCH")
        if view.status != "CREATED":
            # Already dispatched (or terminal) on an earlier attempt.
            self.sync(now=now)
            return self._ledger.get(view.client_order_id)
        if not isinstance(self._adapter, PaperBrokerAdapter):
            raise ValueError("UNSUPPORTED_OFFLINE_ADAPTER")
        if view.side == "SELL":
            self._require_legacy_sell_accountable(view.qty, view.limit_price)
        reduce_only = view.side == "SELL"
        self._assert_dispatchable(reduce_only=reduce_only)
        # A stale observation or quarantine must refuse before the durable
        # SENT claim; retain the CREATED intent and existing obligations.
        with self._book.local_dispatch_fence(reduce_only=reduce_only):
            self._assert_dispatchable(reduce_only=reduce_only)
            if (reserved_snapshot is not None
                    and self._book.snapshot() != reserved_snapshot):
                raise ValueError("STALE_POST_RESERVATION_SNAPSHOT")
            view = self._ledger.mark_sent(
                view.client_order_id, now=now, require_dispatch_slot=True)
            ack = self._adapter.dispatch(
                DispatchRequest(view.symbol, view.side, view.qty,
                                view.limit_price),
                client_order_id=view.client_order_id)
        # A malformed or foreign acknowledgement is not a terminal receipt.
        # Preserve SENT and its reservation until authoritative reconciliation.
        if (not isinstance(ack, DispatchAck)
                or ack.client_order_id != view.client_order_id
                or type(ack.accepted) is not bool
                or (ack.accepted and (not isinstance(ack.broker_order_id, str)
                                      or not ack.broker_order_id))
                or (not ack.accepted and ack.broker_order_id is not None)):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("VENUE_ACK_IDENTITY_DIVERGENCE")
        if not ack.accepted:
            # Only a matching explicit local refusal with no contradictory
            # order is eligible for the existing release path. This is
            # immediate containment, not a durable dispatch-attempt receipt.
            expected_reason = ("INSUFFICIENT_CASH" if view.side == "BUY"
                               else "INSUFFICIENT_SHARES")
            existing = self._inspect_venue(
                self._adapter.order_by_client, view.client_order_id)
            if ack.reason != expected_reason or existing is not None:
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_ACK_REJECTION_DIVERGENCE")
            # A matching reason plus an absent lookup is not proof that
            # this attempt was refused: acceptance may arrive after the read.
            # Until the common owner supplies durable attempt-bound evidence,
            # keep SENT (or a concurrent ACK) discoverable for settlement.
            # Never commit terminal rejection or release a hold on absence.
            try:
                if self._ledger.get(view.client_order_id) != view:
                    raise ValueError("REJECT_STATE_CHANGED")
                raise RuntimeError("UNPROVEN_DISPATCH_REFUSAL")
            except Exception as exc:
                try:
                    self._book.finish_reconciliation(None, fatal=True)
                except Exception as persistence_error:
                    raise VenueInspectionGuardPersistenceError(
                        exc, persistence_error) from persistence_error
                raise
        # A positive acknowledgement is not sufficient to bind the ledger
        # recovery selector. Verify the asserted local order and its terms
        # before recording the venue ID; leave SENT recoverable on ambiguity.
        # This preflight is not a durable, authenticated dispatch receipt.
        venue = self._inspect_venue(
            self._adapter.order_by_client, view.client_order_id)
        if (not isinstance(venue, BrokerOrderView)
                or venue.broker_order_id != ack.broker_order_id
                or venue.status == "REJECTED"):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("VENUE_ACK_IDENTITY_DIVERGENCE")
        self._validated_sync_receipts(
            view, venue, order_error="VENUE_ACK_IDENTITY_DIVERGENCE",
            fill_error="VENUE_ACK_IDENTITY_DIVERGENCE")
        return self._ledger.mark_acked(view.client_order_id,
                                       ack.broker_order_id, now=now)

    def _settle_local_reject(self, view, reason, now):
        """Release only after committing an unsent local rejection."""
        if view.status != "CREATED":
            raise ValueError("REJECT_STATE_CHANGED")
        rejected = self._ledger.mark_rejected(
            view.client_order_id, reason, now=now, require_created=True)
        if (rejected.status != "REJECTED" or rejected.broker_order_id is not None
                or rejected.filled != 0):
            raise RuntimeError("LOCAL_REJECTION_DIVERGENCE")
        if rejected.side == "BUY":
            self._release_proven_local_rejection(rejected)
        else:
            self._release_reservation(rejected)

    def _inspect_venue(self, read, *args):
        """Contain a failed local venue read without inventing a verdict.

        A read exception is not a rejection, cancellation or proof of absence.
        Latch the existing persistent dispatch veto and retain all obligations.
        Successful later evidence can still settle already accepted fills.
        This is exception containment, not pre-inspection owner fencing.
        """
        try:
            return read(*args)
        except Exception as exc:
            try:
                self._book.finish_reconciliation(None, fatal=True)
            except Exception as persistence_error:
                # Distinguish an unconfirmed quarantine from a committed
                # FATAL latch. Preserve both original failures for recovery.
                # Do not retry indefinitely or catch process interruptions.
                raise VenueInspectionGuardPersistenceError(
                    exc, persistence_error) from persistence_error
            raise RuntimeError("VENUE_INSPECTION_FAILED") from exc

    def _release_proven_local_rejection(self, view):
        receipt = self._ledger.local_rejection_receipt(view.client_order_id)
        if (receipt != view or self._inspect_venue(
                self._adapter.order_by_client, view.client_order_id) is not None):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("LOCAL_REJECTION_DIVERGENCE")
        try:
            self._book.cancel_remaining(
                view.client_order_id,
                expected_unfilled_order=(view.symbol, view.qty,
                                         view.limit_price, view.stop_price))
        except ValueError:
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _release_reservation(self, view):
        if view.side == "BUY":
            self._book.cancel_remaining(view.client_order_id)
        else:
            # Merged #30 has no independent sell hold to release.
            # Venue/ledger open-sell quantities guard share overcommit.
            return

    # ---- cancel -------------------------------------------------------------

    def cancel(self, client_order_id, *, now):
        """Cancel an order; venue cancel is synchronous in the paper adapter."""
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        view = self._ledger.get(client_order_id)
        if view is None:
            raise ValueError("UNKNOWN_ORDER")
        if view.status == "SENT":
            self.sync(now=now)
            view = self._ledger.get(client_order_id)
            if view.status == "SENT":
                raise ValueError("UNRESOLVED_DISPATCH")
        if view.status == "CREATED":
            # The prior read is not a cancellation receipt. If dispatch won
            # before the ledger write lock, fail closed and retain exposure.
            cancelled = self._ledger.request_cancel(
                client_order_id, now=now, require_created=True)
            if (cancelled.status != "CANCELLED"
                    or cancelled.broker_order_id is not None
                    or cancelled.filled != 0):
                raise RuntimeError("UNCONFIRMED_LOCAL_CANCEL")
            if cancelled.side == "BUY":
                self._release_proven_local_cancellation(cancelled)
            else:
                self._release_reservation(cancelled)
        elif view.status in ("ACKED", "PARTIALLY_FILLED"):
            self._ledger.request_cancel(client_order_id, now=now)
            self._adapter.cancel(view.broker_order_id)
            self.sync(now=now)
        elif (view.status == "CANCELLED" and view.side == "BUY"
                and view.broker_order_id is None
                and any(ident == client_order_id for ident, *_rest
                        in self._book.snapshot().pending)):
            self._recover_local_cancellation_hold(view)
        return self._ledger.get(client_order_id)

    # ---- venue events / recovery ---------------------------------------------

    def advance(self, marks, *, at, _reconciliation_token=None):
        """Feed caller-asserted marks to the venue, then settle fills."""
        with self._book._local_bulk_venue_fence(
                reconciliation_token=_reconciliation_token):
            events = self._adapter.advance(marks, at=at)
        if _reconciliation_token is None:
            self.sync(now=at)
        else:
            self.sync(now=at, _reconciliation_token=_reconciliation_token)
        return events

    def expire_session(self, *, at):
        """Expire venue DAY orders at session end, then settle the fallout."""
        with self._book._local_bulk_venue_fence():
            expired = self._adapter.expire_session(at=at)
        self.sync(now=at)
        return expired

    def sync(self, *, now, _reconciliation_token=None):
        """Idempotently reconcile ledger orders against asserted venue truth.

        Applies fills to ledger then book, resolves positive SENT lost-ack
        evidence, and releases reservations on venue-terminal orders. Missing
        SENT orders remain unresolved: a lookup cannot fence in-flight
        dispatch. Reconciliation continues to block new dispatch.
        """
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        actions = []
        self._recover_terminal_buy_fills()
        self._recover_local_rejection_holds()
        self._recover_unfilled_venue_terminal_holds()
        for view in self._ledger.open_orders():
            venue = (self._inspect_venue(self._adapter.order_status,
                                         view.broker_order_id)
                     if view.broker_order_id else
                     self._inspect_venue(self._adapter.order_by_client,
                                         view.client_order_id))
            if venue is None:
                if view.status == "SENT":
                    # SENT precedes adapter.dispatch. A concurrent lookup
                    # may see no order before dispatch commits; an in-memory
                    # venue restart can also lose the history. Neither is a
                    # terminal receipt. Retain the hold and LOST_ACK gate.
                    actions.append(f"UNRESOLVED_DISPATCH:{view.client_order_id}")
                elif view.status == "CREATED":
                    continue  # reserved but never sent; caller may retry
                else:
                    self._book.finish_reconciliation(None, fatal=True)
                    raise RuntimeError("VENUE_ORDER_MISSING")
                continue
            receipts = self._validated_sync_receipts(view, venue)
            if view.status == "SENT":
                view = self._ledger.mark_acked(view.client_order_id,
                                               venue.broker_order_id, now=now)
                actions.append(f"ACKED:{view.client_order_id}")
            # For a partially filled terminal BUY, never blindly reapply
            # previously ledger-recorded fills. A missing book receipt may
            # instead be a substituted ID with the same settled amount.
            # The checked terminal release compares the entire settled
            # receipt set; incomplete evidence retains the hold and vetoes
            # admission, rather than attempting unsafe financial repair.
            partial_terminal_buy = (
                view.side == "BUY" and venue.status in ("CANCELLED", "EXPIRED")
                and 0 < venue.filled < view.qty)
            recorded_ids = (
                {receipt.fill_id for receipt in self._ledger.fills(view.client_order_id)}
                if partial_terminal_buy else set())
            new_receipts = tuple(fill for fill in receipts
                                 if fill.fill_id not in recorded_ids)
            terminal_guard = None
            if partial_terminal_buy and new_receipts:
                # Retain accepted ledger evidence, but never post new book
                # fills against a conflicting prior receipt set. The book
                # checks the complete prefix and posts the batch under one
                # write transaction. This is not cross-store atomicity.
                prior = tuple(sorted(
                    (f.fill_id, f.qty, f.price, f.fee)
                    for f in receipts if f.fill_id in recorded_ids))
                incoming = tuple((f.fill_id, f.qty, f.price, f.fee)
                                 for f in new_receipts)
                try:
                    # Interim local containment: publish the durable guard
                    # before either accepted-receipt store can commit.
                    # A cold restart must not admit new exposure if this
                    # process dies between the two financial commits.
                    if _reconciliation_token is None:
                        terminal_guard = self._book.begin_reconciliation()
                    self._require_terminal_reconciliation_owner(
                        terminal_guard if _reconciliation_token is None
                        else _reconciliation_token)
                    if self._inspect_venue(self._adapter.order_by_client,
                                           view.client_order_id) != venue:
                        raise ValueError("TERMINAL_BUY_RESERVATION_DIVERGENCE")
                    for fill in new_receipts:
                        self._ledger.record_fill(
                            view.client_order_id, fill.fill_id, fill.qty,
                            fill.price, fee=fill.fee,
                            occurred_at=fill.occurred_at, now=now)
                    view = self._ledger.get(view.client_order_id)
                    self._book.record_mixed_terminal_buy_fills(
                        view.client_order_id,
                        expected_order=(view.symbol, view.qty, view.limit_price,
                                        view.stop_price),
                        prior_receipts=prior, new_receipts=incoming)
                except Exception as exc:
                    try:
                        self._book.finish_reconciliation(None, fatal=True)
                    except Exception as persistence_error:
                        raise VenueInspectionGuardPersistenceError(
                            exc, persistence_error) from persistence_error
                    raise
            elif view.side == "BUY" and not partial_terminal_buy and receipts:
                # Persist accepted obligations first. Validate the complete
                # book receipt subset before applying any additional debit.
                for fill in receipts:
                    self._ledger.record_fill(
                        view.client_order_id, fill.fill_id, fill.qty,
                        fill.price, fee=fill.fee,
                        occurred_at=fill.occurred_at, now=now)
                view = self._ledger.get(view.client_order_id)
                self._settle_verified_buy_batch(view, receipts)
            else:
                for fill in new_receipts:
                    self._record_fill(view, fill, now)
                    view = self._ledger.get(view.client_order_id)
            if partial_terminal_buy:
                # A matching asserted venue receipt is not proof that the
                # book has settled every accepted fill. Reject known mismatch
                # before publishing CANCEL_PENDING/CANCELLED/EXPIRED. The
                # release still rechecks under its own write lock; this is
                # not an atomic or authenticated cross-store transition.
                settled = tuple(sorted(
                    (fill.fill_id, fill.qty, fill.price, fill.fee)
                    for fill in receipts))
                try:
                    # Direct legacy sync may not have the runner's outer
                    # reconciliation guard. Keep an owned CHECKING marker
                    # across preflight, terminal publication and release.
                    # Never clear an existing guard owned by another path.
                    # This is local containment, not independent prearm or
                    # atomic cross-store settlement.
                    if _reconciliation_token is None and not new_receipts:
                        terminal_guard = self._book.begin_reconciliation()
                    self._require_terminal_reconciliation_owner(
                        terminal_guard if _reconciliation_token is None
                        else _reconciliation_token)
                    self._book._preflight_partial_terminal_release(
                        view.client_order_id,
                        expected_settled_order=((view.symbol, view.qty,
                                                 view.limit_price, view.stop_price),
                                                settled))
                except Exception as exc:
                    try:
                        self._book.finish_reconciliation(None, fatal=True)
                    except Exception as persistence_error:
                        raise VenueInspectionGuardPersistenceError(
                            exc, persistence_error) from persistence_error
                    raise
            if (venue.status == "CANCELLED" and view.status
                    in ("ACKED", "PARTIALLY_FILLED", "CANCEL_PENDING")):
                # The ledger forbids ACKED->CANCELLED directly; land the
                # in-flight cancel first, then the terminal state.
                if view.status != "CANCEL_PENDING":
                    view = self._ledger.request_cancel(view.client_order_id,
                                                       now=now)
                terminal = self._ledger.mark_cancelled(view.client_order_id, now=now)
                self._release_venue_cancel_or_expiry(terminal)
                actions.append(f"CANCELLED:{view.client_order_id}")
            elif venue.status == "FILLED" and view.status != "FILLED":
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_LEDGER_DIVERGENCE")
            elif venue.status == "REJECTED":
                terminal = self._ledger.mark_rejected(
                    view.client_order_id, "VENUE_REJECTED", now=now)
                if terminal.side == "BUY":
                    self._release_unfilled_venue_terminal_hold(terminal)
                else:
                    self._release_reservation(terminal)
                actions.append(f"REJECTED:{view.client_order_id}")
            elif venue.status == "EXPIRED":
                terminal = self._ledger.mark_expired(view.client_order_id, now=now)
                self._release_venue_cancel_or_expiry(terminal)
                actions.append(f"EXPIRED:{view.client_order_id}")
            if terminal_guard is not None:
                # Do not clear in finally. Death, exception or uncertain
                # release must leave the durable admission veto intact.
                self._book.finish_reconciliation(terminal_guard, fatal=False)
        # A local cancellation conflict must not prevent previously accepted
        # unrelated open-order fills from settling. No dispatch occurs here.
        self._recover_local_cancellation_holds()
        return tuple(actions)

    def _require_terminal_reconciliation_owner(self, owner):
        # None is not ownership. Only a bound synchronous runner owner,
        # an owned local token, or an irreversible FATAL permits legacy
        # terminal settlement. This check is NOT an atomic writer fence
        # or independent authenticated authority.
        if owner is not None and type(owner) is not str:
            raise ValueError("TERMINAL_RECONCILIATION_OWNER_REQUIRED")
        required = (("CHECKING", owner) if owner is not None else ("FATAL", None))
        if self._book._guard_state() != required:
            raise ValueError("TERMINAL_RECONCILIATION_OWNER_REQUIRED")

    def _validated_sync_receipts(self, view, venue, *,
                                 order_error="SYNC_RECEIPT_DIVERGENCE",
                                 fill_error="SYNC_RECEIPT_DIVERGENCE",
                                 allow_terminal_rejection=False):
        """Preflight a complete asserted local order/fill batch before posting.

        Compare existing immutable ledger receipts without changing their
        precision. This is not vendor authentication, a durable receipt
        version, or the common financial transaction owner. A mismatch
        latches the existing FATAL guard before returning an error.
        """
        def diverged(error=fill_error):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)

        if (not isinstance(venue, BrokerOrderView)
                or view.status == "CREATED"
                or type(venue.broker_order_id) is not str
                or not _RECEIPT_ID.fullmatch(venue.broker_order_id)
                or (view.broker_order_id is not None
                    and venue.broker_order_id != view.broker_order_id)
                or venue.client_order_id != view.client_order_id
                or venue.symbol != view.symbol or venue.side != view.side
                or type(venue.qty) is not int or venue.qty != view.qty
                or not _money(venue.limit_price)
                or venue.limit_price != view.limit_price
                or type(venue.status) is not str or venue.status not in VENUE_STATUSES
                or type(venue.filled) is not int
                or not 0 <= venue.filled <= view.qty
                or ((venue.status == "FILLED") != (venue.filled == view.qty))
                or (venue.status in ("ACCEPTED", "REJECTED") and venue.filled != 0)
                or (venue.status == "PARTIALLY_FILLED" and venue.filled == 0)
                or (venue.status == "REJECTED"
                    and not (view.status in ("SENT", "ACKED")
                             or (allow_terminal_rejection
                                 and view.status == "REJECTED"
                                 and view.terminal_reason == "VENUE_REJECTED"
                                 and view.broker_order_id is not None)))):
            diverged(order_error)

        receipts = self._inspect_venue(self._adapter.fills, venue.broker_order_id)
        if type(receipts) is not tuple or len(receipts) > view.qty:
            diverged()
        by_id = {}
        for fill in receipts:
            if (not isinstance(fill, FillEvent)
                    or type(fill.fill_id) is not str or not _RECEIPT_ID.fullmatch(fill.fill_id)
                    or fill.fill_id in by_id
                    or fill.client_order_id != view.client_order_id
                    or fill.broker_order_id != venue.broker_order_id
                    or fill.symbol != view.symbol or fill.side != view.side
                    or type(fill.qty) is not int or not 0 < fill.qty <= view.qty
                    or not _money(fill.price)
                    or not isinstance(fill.fee, D) or not fill.fee.is_finite()
                    or fill.fee < 0
                    or (view.side == "BUY" and fill.price > view.limit_price)
                    or (view.side == "SELL" and fill.price < view.limit_price)):
                diverged()
            try:
                valid_time = (_aware(fill.occurred_at)
                              and fill.occurred_at.astimezone(timezone.utc) is not None)
            except (OverflowError, ValueError, TypeError):
                valid_time = False
            if not valid_time:
                diverged()
            by_id[fill.fill_id] = fill
        if sum(fill.qty for fill in receipts) != venue.filled:
            diverged()

        recorded = self._ledger.fills(view.client_order_id)
        if sum(receipt.qty for receipt in recorded) != view.filled:
            diverged()
        for receipt in recorded:
            fill = by_id.get(receipt.fill_id)
            if (fill is None or fill.qty != receipt.qty
                    or fill.price != receipt.price or fill.fee != receipt.fee):
                diverged()
            try:
                same_time = (fill.occurred_at.astimezone(timezone.utc)
                             == receipt.occurred_at.astimezone(timezone.utc))
            except (OverflowError, ValueError):
                same_time = False
            if not same_time:
                diverged()
        return receipts

    def _recover_local_rejection_holds(self):
        """Heal a crash after a marked local veto, not ambiguous venue absence."""
        pending = {ident for ident, _sym, _qty, _value
                   in self._book.snapshot().pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if (view.client_order_id in pending and view.side == "BUY"
                    and view.status == "REJECTED"
                    and self._ledger.local_rejection_receipt(view.client_order_id)
                        is not None):
                self._release_proven_local_rejection(view)

    def _inspect_local_cancellation_receipt(self, client_order_id):
        """An unreadable local proof is not evidence of absence or release."""
        try:
            return self._ledger.local_cancellation_receipt(client_order_id)
        except Exception as exc:
            try:
                self._book.finish_reconciliation(None, fatal=True)
            except Exception as persistence_error:
                raise LocalCancellationReceiptGuardPersistenceError(
                    exc, persistence_error) from persistence_error
            raise RuntimeError("LOCAL_CANCEL_RECEIPT_INSPECTION_FAILED") from exc

    def _release_proven_local_cancellation(self, view):
        # Receipt proof is necessary; conflicting asserted venue history or
        # immutable hold terms forbid release. The guarded venue reader
        # preserves both read and guard-persistence failures.
        if (view.session_id != self._ledger.session_id or view.mode != "paper"
                or self._inspect_local_cancellation_receipt(view.client_order_id) != view):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("LOCAL_CANCEL_DIVERGENCE")
        if self._inspect_venue(self._adapter.order_by_client,
                               view.client_order_id) is not None:
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("LOCAL_CANCEL_DIVERGENCE")
        try:
            self._book.cancel_remaining(
                view.client_order_id,
                expected_unfilled_order=(view.symbol, view.qty,
                                         view.limit_price, view.stop_price))
        except ValueError:
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _recover_local_cancellation_hold(self, view):
        receipt = self._inspect_local_cancellation_receipt(view.client_order_id)
        if receipt is not None:
            self._release_proven_local_cancellation(receipt)

    def _recover_local_cancellation_holds(self):
        """Repair only CREATED-only local cancellations; not SENT absence."""
        pending = {ident for ident, _sym, _qty, _value
                   in self._book.snapshot().pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if (view.client_order_id in pending and view.side == "BUY"
                    and view.status == "CANCELLED"
                    and view.broker_order_id is None):
                self._recover_local_cancellation_hold(view)

    def _recover_unfilled_venue_terminal_holds(self):
        """Replay acknowledged cancellation/expiry and venue rejection holds.

        Positive terminal evidence must agree by both venue identifiers.
        Partial terminal release checks complete already-settled receipts;
        missing or conflicting evidence retains the hold. Separate stores
        and a nonpersistent simulated venue still require a common owner.
        """
        snapshot = self._book.snapshot()
        pending = {ident for ident, _sym, _qty, _value in snapshot.pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if (view.client_order_id not in pending or view.side != "BUY"
                    or view.status not in ("CANCELLED", "EXPIRED", "REJECTED")
                    or view.broker_order_id is None):
                continue
            if view.status == "REJECTED":
                self._release_unfilled_venue_terminal_hold(view)
            else:
                self._release_venue_cancel_or_expiry(view)

    def _release_venue_cancel_or_expiry(self, view):
        """Require matching terminal evidence on normal BUY release and replay."""
        if view.side != "BUY":
            self._release_reservation(view)
        elif view.filled == 0:
            self._release_unfilled_venue_terminal_hold(view)
        else:
            self._release_partial_venue_terminal_hold(view)

    def _release_partial_venue_terminal_hold(self, view):
        error = "VENUE_TERMINAL_HOLD_DIVERGENCE"
        if (view.side != "BUY" or view.status not in ("CANCELLED", "EXPIRED")
                or view.broker_order_id is None or not 0 < view.filled < view.qty):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)
        venue = self._inspect_venue(self._adapter.order_status,
                                    view.broker_order_id)
        by_client = self._inspect_venue(self._adapter.order_by_client,
                                        view.client_order_id)
        if (view.session_id != self._ledger.session_id
                or view.session_id != self._book.snapshot().session_id
                or view.mode != "paper"
                or not isinstance(venue, BrokerOrderView)
                or not isinstance(by_client, BrokerOrderView)
                or venue != by_client or venue.status != view.status
                or venue.filled != view.filled or not _money(venue.avg_fill_price)):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)
        receipts = self._validated_sync_receipts(
            view, venue, order_error=error, fill_error=error)
        if self._ledger.get(view.client_order_id) != view:
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)
        settled = tuple(sorted(
            (fill.fill_id, fill.qty, fill.price, fill.fee) for fill in receipts))
        try:
            self._book.cancel_remaining(
                view.client_order_id,
                expected_settled_order=((view.symbol, view.qty, view.limit_price,
                                         view.stop_price), settled))
        except ValueError:
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _release_unfilled_venue_terminal_hold(self, view):
        if (view.side != "BUY"
                or view.status not in ("CANCELLED", "EXPIRED", "REJECTED")
                or (view.status == "REJECTED"
                    and view.terminal_reason != "VENUE_REJECTED")
                or view.broker_order_id is None or view.filled != 0):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("VENUE_TERMINAL_HOLD_DIVERGENCE")
        error = "VENUE_TERMINAL_HOLD_DIVERGENCE"
        venue = self._inspect_venue(self._adapter.order_status,
                                    view.broker_order_id)
        by_client = self._inspect_venue(self._adapter.order_by_client,
                                        view.client_order_id)
        if (view.session_id != self._ledger.session_id
                or view.session_id != self._book.snapshot().session_id
                or view.mode != "paper"
                or not isinstance(venue, BrokerOrderView)
                or not isinstance(by_client, BrokerOrderView)
                or venue != by_client or venue.status != view.status
                or venue.filled != 0 or venue.avg_fill_price is not None):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)
        receipts = self._validated_sync_receipts(
            view, venue, order_error=error, fill_error=error,
            allow_terminal_rejection=(view.status == "REJECTED"))
        if receipts or self._ledger.get(view.client_order_id) != view:
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(error)
        try:
            self._book.cancel_remaining(
                view.client_order_id,
                expected_unfilled_order=(view.symbol, view.qty,
                                         view.limit_price, view.stop_price))
        except Exception as exc:
            if isinstance(exc, ValueError) or view.status == "REJECTED":
                try:
                    self._book.finish_reconciliation(None, fatal=True)
                except Exception as persistence_error:
                    raise VenueInspectionGuardPersistenceError(
                        exc, persistence_error) from persistence_error
            raise

    def _recover_terminal_buy_fills(self):
        """Replay only ledger-terminal BUYs with outstanding book holds.

        A final ledger commit can precede a failed book commit. Require the
        same terminal order and complete immutable receipts from the local
        simulated venue before touching the book. Keep the existing book
        vetoes (including daily-loss halt) and receipt deduplication intact.
        This narrow recovery does not authorize dispatch or resolve SELLs.
        """
        pending = {ident for ident, _sym, _qty, _value
                   in self._book.snapshot().pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if view.status != "FILLED" or view.side != "BUY":
                continue
            if view.client_order_id not in pending:
                continue
            venue = (self._inspect_venue(self._adapter.order_status,
                                         view.broker_order_id)
                     if view.broker_order_id else None)
            if (not isinstance(venue, BrokerOrderView)
                    or venue.status != "FILLED"
                    or view.broker_order_id is None):
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("TERMINAL_BUY_ORDER_DIVERGENCE")
            # Use exactly the same typed, bounded preflight as open-order
            # synchronization. For a terminal BUY, view.filled == view.qty;
            # complete recorded receipts must match all asserted quantities.
            self._validated_sync_receipts(
                view, venue, order_error="TERMINAL_BUY_ORDER_DIVERGENCE",
                fill_error="TERMINAL_BUY_FILL_DIVERGENCE")
            recorded = self._ledger.fills(view.client_order_id)
            self._settle_verified_buy_batch(view, recorded)

    def _settle_verified_buy_batch(self, view, receipts):
        """Settle a verified local receipt set in one book write transaction.

        Ledger/venue preflight is not independent cross-store authentication.
        Preserve ledger-ahead recovery and the existing halt veto.
        """
        batch = tuple((f.fill_id, f.qty, f.price, f.fee) for f in receipts)
        if not batch:
            raise ValueError("TERMINAL_BUY_RESERVATION_DIVERGENCE")
        try:
            first_id, qty, price, fee = batch[0]
            self._book.record_hypothetical_fill(
                view.client_order_id, first_id, qty, price, fee=fee,
                expected_order=(view.symbol, view.qty, view.limit_price,
                                view.stop_price),
                verified_batch=batch)
        except ValueError as exc:
            if str(exc) in ("TERMINAL_BUY_RESERVATION_DIVERGENCE",
                            "CONFLICTING_FILL_ID"):
                try:
                    self._book.finish_reconciliation(None, fatal=True)
                except Exception as persistence_error:
                    raise BuySettlementGuardPersistenceError(
                        exc, persistence_error) from persistence_error
            raise

    def _record_fill(self, view, fill, now):
        """Record a venue fill in ledger then book; both dedupe by fill id."""
        self._ledger.record_fill(view.client_order_id, fill.fill_id, fill.qty,
                                 fill.price, fee=fill.fee,
                                 occurred_at=fill.occurred_at, now=now)
        if view.side == "BUY":
            try:
                self._book.record_hypothetical_fill(
                    view.client_order_id, fill.fill_id, fill.qty,
                    fill.price, fee=fill.fee,
                    expected_order=(view.symbol, view.qty, view.limit_price,
                                    view.stop_price))
            except ValueError as exc:
                if str(exc) == "TERMINAL_BUY_RESERVATION_DIVERGENCE":
                    # Accepted ledger evidence survives the rolled-back book
                    # write. Never settle against conflicting immutable terms.
                    try:
                        self._book.finish_reconciliation(None, fatal=True)
                    except Exception as persistence_error:
                        raise BuySettlementGuardPersistenceError(
                            exc, persistence_error) from persistence_error
                raise
        else:
            self._book.record_hypothetical_sell(fill.fill_id, fill.symbol,
                                                fill.qty, fill.price,
                                                fee=fill.fee, allow_halted=True)
