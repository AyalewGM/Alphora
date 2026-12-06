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
separate databases; a crash between them can leave the ledger ahead. Sync
recovers certain BUY holds and quarantines unsettled SELL receipts; durable
cross-store settlement recovery is not yet implemented.
"""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D, DecimalException, localcontext

from ..decision import (EntryPlan, ExitPlan, MAX_QUOTE_AGE_SECONDS,
                        verified_entry_observation)
from ..orders import OrderLedger
from ..reconcile import Reconciliation
from ..reservations import OfflineReservations
from ..risk import BuyProposal, PaperAccount, validate_buy
from .base import BrokerAdapter, BrokerOrderView, DispatchAck, DispatchRequest

MAX_RECON_AGE_SECONDS = 120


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


class PaperOrderManager:
    """Drives paper order intents through book, ledger and venue."""

    def __init__(self, *, book: OfflineReservations, ledger: OrderLedger,
                 adapter: BrokerAdapter, killswitch=None,
                 _shared_genesis_replay=None, _shared_genesis_risk=None):
        # Explicit fixture-only opt-in. Never infer a shared execution mode
        # from database layout or attach a broker adapter to this seam.
        self._shared_genesis_replay = _shared_genesis_replay
        if _shared_genesis_risk is not None:
            from .._genesis_admission import _GenesisRiskEvidence
            if (_shared_genesis_replay is None
                    or type(_shared_genesis_risk) is not _GenesisRiskEvidence):
                raise ValueError("SHARED_GENESIS_RISK_FIXTURE_REQUIRED")
        self._shared_genesis_risk = _shared_genesis_risk
        if _shared_genesis_replay is None:
            if getattr(adapter, "mode", None) != "paper":
                raise ValueError("REAL_TRADING_DISABLED")
            if not isinstance(book, OfflineReservations) or not isinstance(ledger, OrderLedger):
                raise ValueError("INVALID_MANAGER_COMPONENTS")
            self._require_legacy_store_layout(book, ledger)
        else:
            from .bounded_local_replay import BoundedLocalReplay
            if (adapter is not None or killswitch is not None
                    or type(book) is not OfflineReservations
                    or type(ledger) is not OrderLedger
                    or type(_shared_genesis_replay) is not BoundedLocalReplay
                    or book._db is not ledger._db):
                raise ValueError("SHARED_GENESIS_BINDING_REQUIRED")
        if ledger.session_id != book.snapshot().session_id:
            raise ValueError("SESSION_MISMATCH")
        self._book = book
        self._ledger = ledger
        self._adapter = adapter
        self._switch = killswitch

    @staticmethod
    def _admit_shared_genesis_fixture(*, book, ledger, replay, intent, now,
                                      expected_account=None, expected_reconciliation=None,
                                      risk_evidence=None):
        """Explicit offline-only manager integration seam, not a runtime switch.

        No BrokerAdapter, credentials, external I/O, settlement or session
        rollover. Default manager construction still rejects combined stores.
        Only the existing zero-cost, flat-genesis transaction owner may write;
        the owner revalidates intent/session/enrollment under its write lock.
        """
        from .._genesis_admission import _admit_genesis_buy_fixture
        from .bounded_local_replay import BoundedLocalReplay

        if (type(book) is not OfflineReservations or type(ledger) is not OrderLedger
                or type(replay) is not BoundedLocalReplay
                or book._db is not ledger._db
                or not _aware(now)
                or replay._fee != D(0) or replay._slippage != D(0)
                or replay._guarded_authority is not None):
            raise ValueError("SHARED_GENESIS_BINDING_REQUIRED")
        db = book._db
        if any(name != "main" for _, name, _ in db.execute("PRAGMA database_list")):
            raise ValueError("SHARED_GENESIS_BINDING_REQUIRED")
        return _admit_genesis_buy_fixture(db, book, ledger, replay, intent, now=now,
                                          expected_account=expected_account,
                                          expected_reconciliation=expected_reconciliation,
                                          risk_evidence=risk_evidence)

    def _recheck_shared_flat_opening_fixture(
            self, closing, opening, *, expected_epoch, authority_id,
            account_digest, generation, expected_candidate, calendar,
            expected_calendar_sha256, expected_venue_mic, next_session,
            expected_final_mark_receipt, expected_opening_receipt,
            expected_policy_receipt):
        """Inert flat-opening comparison under the actual shared owner.

        Only a never-used, disconnected local replay is supported here.
        Historical venue timing and full settlement are not yet bound to the
        close/open evidence. A returned candidate cannot authorize rollover,
        reset a halt, advance the epoch or permit dispatch.
        """
        from .._financial_transaction import FinancialTransactionError, _financial_write
        from ..session_equity_history import equity_epoch_snapshot
        from ..session_rollover_flat import recheck_flat_opening_in_owner_transaction

        replay = self._shared_genesis_replay
        if (replay is None or self._adapter is not None or self._switch is not None
                or self._book._db is not self._ledger._db
                or replay._guarded_authority is not None):
            raise ValueError("SHARED_FLAT_OPENING_FIXTURE_REQUIRED")
        db = self._book._db
        identity = dict(authority_id=authority_id, account_digest=account_digest,
                        generation=generation)
        snapshots = {
            "book": self._book._transaction_rows,
            "ledger": self._ledger._transaction_rows,
            "venue": lambda: replay._checkpoint_digest_in_transaction(db),
            "equity": lambda: equity_epoch_snapshot(db, **identity),
        }

        def compare():
            candidate = recheck_flat_opening_in_owner_transaction(
                db, self._book, self._ledger, closing, opening,
                expected_epoch=expected_epoch, expected_candidate=expected_candidate,
                calendar=calendar, expected_calendar_sha256=expected_calendar_sha256,
                expected_venue_mic=expected_venue_mic, next_session=next_session,
                expected_final_mark_receipt=expected_final_mark_receipt,
                expected_opening_receipt=expected_opening_receipt,
                expected_policy_receipt=expected_policy_receipt, **identity)
            venue, count, _, _ = replay._rebuild_with_capacity(db)
            if count != 0 or venue.positions() or venue.open_orders():
                raise FinancialTransactionError("SHARED_FLAT_OPENING_VENUE_HISTORY_UNSUPPORTED")
            actual = venue.account_snapshot()
            if actual != closing.venue or actual != opening.venue:
                raise FinancialTransactionError("SHARED_FLAT_OPENING_VENUE_MISMATCH")
            return candidate

        with _financial_write(db, snapshots) as tx:
            return tx.check(compare)

    @staticmethod
    def _require_legacy_store_layout(book, ledger):
        """Do not attach the legacy multi-commit manager to a combined store.

        Detect persisted component enrollment rather than compare filenames:
        even a cross-wired unrelated counterpart must not make a combined
        financial store eligible for the legacy manager. This is a schema
        preflight, not a writer lock or proof of authenticated identity.
        """
        for db, foreign_metadata in ((book._db, "ledger_meta"),
                                     (ledger._db, "book_meta")):
            if db.execute(
                    "SELECT 1 FROM main.sqlite_master "
                    "WHERE lower(name) IN (?, 'enrollment') LIMIT 1",
                    (foreign_metadata,)).fetchone() is not None:
                raise ValueError("LEGACY_MANAGER_COMBINED_STORE_UNSUPPORTED")

    def _require_legacy_runtime(self):
        if self._shared_genesis_replay is not None:
            raise ValueError("SHARED_GENESIS_LIFECYCLE_UNSUPPORTED")
        self._require_legacy_store_layout(self._book, self._ledger)

    def _require_legacy_dispatch_layout(self):
        """Contain checkpoint-bearing stores until shared dispatch exists.

        Recovery/inspection are deliberately not routed through this preflight.
        Catalog absence is not trusted enrollment evidence, and this read is
        not an atomic dispatch fence for the remaining legacy-only fixtures.
        """
        self._require_legacy_runtime()
        for db in (self._book._db, self._ledger._db):
            if db.execute(
                    "SELECT 1 FROM main.sqlite_master "
                    "WHERE lower(name) GLOB 'session_equity_*' "
                    "OR lower(tbl_name) GLOB 'session_equity_*' "
                    "OR lower(name) = 'book_equity_enrollment' "
                    "OR lower(tbl_name) = 'book_equity_enrollment' LIMIT 1"
            ).fetchone() is not None:
                raise ValueError("LEGACY_CHECKPOINT_DISPATCH_UNSUPPORTED")

    def _require_recon_certificate(self, recon, now, max_age_seconds):
        """Shared read-only certificate preflight; not authenticated evidence."""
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
    def _require_clean_recon(self, recon, now, max_age_seconds):
        """Legacy preflight with additional reconciliation side effects."""
        self._require_recon_certificate(recon, now, max_age_seconds)
        # A cached CLEAN receipt cannot authorize new orders after a
        # SELL fill was journaled but not fully booked.
        self._require_sell_receipts()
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
        # A loss-only halt permits protective exits; a financial integrity
        # quarantine does not. This read is not an atomic dispatch fence.
        if reduce_only and self._book.reconciliation_guarded():
            raise ValueError("PAPER_RECONCILIATION_GUARDED")
        if self._book.snapshot().halted and not reduce_only:
            raise ValueError("PAPER_BOOK_HALTED")

    # ---- order entry -----------------------------------------------------

    def _execute_shared_genesis_entry_fixture(self, plan, account, *, recon,
                                              fee_budget, now, reconciled,
                                              max_recon_age_seconds):
        """Route a witnessed synthetic EntryPlan through the existing owner.

        Only a zero-cost flat genesis BUY is supported. Checkpoint-bearing
        ACK recovery requires separate historical inspection, not entry retry.
        The owner rebuilds financial evidence under its write lock; neither
        this preflight nor caller-supplied receipts authenticate market data.
        """
        from .._genesis_admission import _GenesisBuyIntent

        if (reconciled is not True or type(plan) is not EntryPlan
                or plan.permitted is not True
                or type(plan.proposal) is not BuyProposal
                or type(account) is not PaperAccount
                or type(fee_budget) is not D or fee_budget != D(0)):
            raise ValueError("INVALID_SHARED_GENESIS_PLAN")
        self._require_recon_certificate(recon, now, max_recon_age_seconds)
        if recon.status != "CLEAN" or recon.diffs:
            raise ValueError("STALE_OR_UNCLEAN_RECONCILIATION")
        proposal = plan.proposal
        if (not _cent_price(proposal.price) or not _cent_price(proposal.stop_price)
                or not _money(proposal.quantity)
                or proposal.quantity != proposal.quantity.to_integral_value()
                or proposal.existing_instrument_value != D(0)
                or proposal.pending_included_value != D(0)):
            raise ValueError("INVALID_SHARED_GENESIS_PLAN")
        observation = verified_entry_observation(
            plan, expected_session_id=self._ledger.session_id)
        if observation is None:
            raise ValueError("SHARED_GENESIS_WITNESS_REQUIRED")
        try:
            age = (now.astimezone(timezone.utc) - observation).total_seconds()
        except (OverflowError, ValueError) as exc:
            raise ValueError("STALE_OR_FUTURE_DATA") from exc
        if not 0 <= age <= MAX_QUOTE_AGE_SECONDS:
            raise ValueError("STALE_OR_FUTURE_DATA")
        replay = self._shared_genesis_replay
        if self._shared_genesis_risk is not None:
            observed = observation.strftime("%Y-%m-%dT%H:%M:%SZ")
            if (observation.microsecond != 0
                    or self._shared_genesis_risk.observed_at != observed):
                raise ValueError("SHARED_GENESIS_RISK_WITNESS_MISMATCH")
        intent = _GenesisBuyIntent(
            plan.intent_key, self._ledger.session_id,
            self._book._policy.fingerprint(), replay._enrollment,
            proposal.symbol, int(proposal.quantity),
            proposal.price, proposal.stop_price)
        receipt = self._admit_shared_genesis_fixture(
            book=self._book, ledger=self._ledger, replay=replay,
            intent=intent, now=now, expected_account=account,
            expected_reconciliation=(recon.book_cash, recon.venue_cash,
                                     recon.open_order_count),
            risk_evidence=self._shared_genesis_risk)
        view = self._ledger.get(intent.order_id)
        if (view is None or view.status != "ACKED"
                or view.broker_order_id != receipt["broker_order_id"]):
            raise RuntimeError("SHARED_GENESIS_ACK_DIVERGENCE")
        return view

    def execute_entry(self, plan: EntryPlan, account: PaperAccount, *,
                      recon, fee_budget=D(0), now, reconciled=False,
                      max_recon_age_seconds=MAX_RECON_AGE_SECONDS):
        """Reserve cash, journal, risk-check and dispatch a BUY intent.

        Idempotent across crashes: the same permitted plan always resumes the
        same reservation, ledger record and venue order via the intent key.
        A locally rejected or halted plan never reaches the venue.
        """
        if self._shared_genesis_replay is not None:
            return self._execute_shared_genesis_entry_fixture(
                plan, account, recon=recon, fee_budget=fee_budget, now=now,
                reconciled=reconciled, max_recon_age_seconds=max_recon_age_seconds)
        self._require_legacy_dispatch_layout()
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
        # Atomic cash hold with the book's own risk recheck; vetoes propagate
        # before any ledger record exists. Idempotent retry is a no-op.
        self._book.reserve_buy(plan.intent_key, account, proposal,
                               fee_budget=fee_budget, reconciled=True)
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
        return self._send(view, now=now)

    # ---- order exit --------------------------------------------------------

    def execute_exit(self, plan: ExitPlan, *, symbol, limit_price, recon,
                     fee_budget=D(0), now,
                     max_recon_age_seconds=MAX_RECON_AGE_SECONDS):
        """Dispatch a verified reduce-only synthetic SELL.

        Merged #30 is the sole position/cash ledger; its recorded synthetic
        SELL receipt is authoritative. No competing sell reservation ledger.
        A daily-loss book halt allows reduce-only exits; a manual file halt
        blocks all orders. The venue reserves shares against overcommit.
        """
        self._require_legacy_dispatch_layout()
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
        # The current book cannot reserve SELL cash or settle negative net
        # proceeds. Reject BEFORE creating a durable intent, even when the
        # standalone simulator has enough cash. A supplied fee_budget is
        # not authoritative; require the configured venue's read-only check.
        fee_checker = getattr(self._adapter, "require_sell_proceeds_fund_fee", None)
        if not callable(fee_checker):
            raise ValueError("UNVERIFIED_SELL_FEE_FUNDING")
        fee_checker(qty, limit_price)
        view = self._ledger.create(
            plan.intent_key, symbol=symbol, side="SELL", qty=qty,
            limit_price=limit_price, stop_price=None, now=now)
        self._assert_dispatchable(reduce_only=True)
        return self._send(view, now=now)

    # ---- shared send path --------------------------------------------------

    def _send(self, view, *, now):
        """mark_sent -> adapter.dispatch -> ack/reject, crash-safe.

        CREATED orders claim the durable SENT slot immediately before
        dispatch. A crash after that claim requires positive reconciliation
        evidence; retry cannot claim an ambiguous SENT a second time.
        """
        self._require_legacy_dispatch_layout()
        if view.status == "SENT":
            raise ValueError("UNRESOLVED_DISPATCH")
        if view.status == "CREATED":
            view = self._ledger.mark_sent(
                view.client_order_id, now=now, require_dispatch_slot=True)
        if view.status != "SENT":
            # Already dispatched (or terminal) on an earlier attempt.
            self.sync(now=now)
            return self._ledger.get(view.client_order_id)
        # The halt file is checked immediately before venue exposure too —
        # it may have appeared between the entry checks and this dispatch.
        self._assert_dispatchable(reduce_only=(view.side == "SELL"))
        self._require_legacy_dispatch_layout()
        ack = self._adapter.dispatch(
            DispatchRequest(view.symbol, view.side, view.qty,
                            view.limit_price),
            client_order_id=view.client_order_id)
        # A foreign or malformed synchronous receipt is not evidence of
        # either acceptance or rejection. Keep the durable SENT claim/hold.
        if (not isinstance(ack, DispatchAck)
                or ack.client_order_id != view.client_order_id
                or type(ack.accepted) is not bool
                or (ack.accepted and (not isinstance(ack.broker_order_id, str)
                                      or not ack.broker_order_id))
                or (not ack.accepted and ack.broker_order_id is not None)):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError("VENUE_ACK_IDENTITY_DIVERGENCE")
        if ack.accepted:
            self._require_venue_order_identity(
                view, self._adapter.order_by_client(view.client_order_id),
                expected_broker_id=ack.broker_order_id,
                reason="VENUE_ACK_IDENTITY_DIVERGENCE")
        if not ack.accepted:
            # Only the current local venue's explicit pre-admission refusal
            # is eligible for release. A missing lookup alone is never proof
            # of rejection; conflicts or unknown reasons are ambiguous.
            expected_reason = ("INSUFFICIENT_CASH" if view.side == "BUY"
                               else "INSUFFICIENT_SHARES")
            try:
                existing = self._adapter.order_by_client(view.client_order_id)
            except Exception as exc:
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_ACK_REJECTION_DIVERGENCE") from exc
            if ack.reason != expected_reason or existing is not None:
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_ACK_REJECTION_DIVERGENCE")
            self._ledger.mark_dispatch_refused(view.client_order_id,
                                               ack.reason, now=now)
            self._release_reservation(view)
            return self._ledger.get(view.client_order_id)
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

    def _release_proven_local_rejection(self, view):
        receipt = self._ledger.local_rejection_receipt(view.client_order_id)
        if receipt != view or self._adapter.order_by_client(view.client_order_id) is not None:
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
        if self._shared_genesis_replay is not None:
            from .._genesis_admission import _cancel_genesis_buy_fixture
            return _cancel_genesis_buy_fixture(
                self._book._db, self._book, self._ledger,
                self._shared_genesis_replay, client_order_id, now=now,
                risk_evidence=self._shared_genesis_risk)
        self._require_legacy_runtime()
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
                and any(ident == client_order_id for ident, *_rest
                        in self._book.snapshot().pending)):
            # An interrupted local cancellation can leave a terminal ledger
            # row with a live hold. A direct retry must use the same receipt
            # guard as sync, never infer release from terminal status alone.
            self._recover_local_cancellation_hold(view)
            if view.broker_order_id is not None and view.filled == 0:
                self._recover_unfilled_venue_terminal_hold(view)
        return self._ledger.get(client_order_id)

    # ---- venue events / recovery ---------------------------------------------

    def advance(self, marks, *, at):
        """Feed caller-asserted marks to the venue, then settle fills."""
        if self._shared_genesis_replay is not None:
            from .._genesis_admission import _settle_genesis_full_buy_fixture
            fill = _settle_genesis_full_buy_fixture(
                self._book._db, self._book, self._ledger,
                self._shared_genesis_replay, None, marks=marks, at=at)
            return (fill,)
        # Advancing the simulated venue can create new fill receipts. An
        # enrolled split store cannot safely book those receipts under its
        # legacy multi-commit path. Existing receipt recovery stays in sync.
        self._require_legacy_dispatch_layout()
        events = self._adapter.advance(marks, at=at)
        self.sync(now=at)
        return events

    def expire_session(self, *, at):
        """Expire venue DAY orders at session end, then settle the fallout."""
        self._require_legacy_runtime()
        expired = self._adapter.expire_session(at=at)
        self.sync(now=at)
        return expired

    def sync(self, *, now):
        """Idempotently reconcile ledger orders against asserted venue truth.

        Applies fills to ledger then book, resolves positive SENT lost-ack
        evidence, and releases reservations on venue-terminal orders. Missing
        SENT orders remain unresolved: a lookup cannot fence in-flight
        dispatch. Reconciliation continues to block new dispatch.
        """
        self._require_legacy_runtime()
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        actions = []
        self._require_sell_receipts()
        self._recover_terminal_buy_fills()
        self._recover_local_rejection_holds()
        self._recover_local_cancellation_holds()
        self._recover_unfilled_venue_terminal_holds()
        for view in self._ledger.open_orders():
            venue = (self._adapter.order_status(view.broker_order_id)
                     if view.broker_order_id else
                     self._adapter.order_by_client(view.client_order_id))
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
                    raise RuntimeError("VENUE_ORDER_MISSING")
                continue
            # Validate immutable identity before binding a lost ACK or
            # accepting a zero-fill working response. Terminal BUYs retain
            # their existing explicit error contract.
            if not isinstance(venue, BrokerOrderView):
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_ORDER_IDENTITY_DIVERGENCE")
            reason = ("VENUE_TERMINAL_HOLD_DIVERGENCE"
                      if view.side == "BUY" and venue.status in
                      ("CANCELLED", "REJECTED", "EXPIRED") and venue.filled == 0
                      else "VENUE_ORDER_IDENTITY_DIVERGENCE")
            self._require_venue_order_identity(
                view, venue, expected_broker_id=view.broker_order_id,
                reason=reason)
            if view.status == "SENT":
                self._require_venue_order_identity(
                    view, self._adapter.order_status(venue.broker_order_id),
                    expected_broker_id=venue.broker_order_id, reason=reason)
                view = self._ledger.mark_acked(view.client_order_id,
                                               venue.broker_order_id, now=now)
                actions.append(f"ACKED:{view.client_order_id}")
            # A claimed zero-fill terminal BUY must not admit contradictory
            # fills or order identity into the ledger before releasing a hold.
            if (view.side == "BUY" and venue.status in
                    ("CANCELLED", "REJECTED", "EXPIRED") and venue.filled == 0):
                self._require_unfilled_venue_terminal_evidence(view, venue.status)
                # Do not consume a second, potentially contradictory fill list.
                # The terminal release guard revalidates zero fills after commit.
                fills = ()
            else:
                fills = tuple(self._adapter.fills(venue.broker_order_id))
                self._require_fill_batch_identity(view, fills)
                try:
                    self._ledger.preflight_fill_batch(view.client_order_id, fills)
                except ValueError as exc:
                    self._book.finish_reconciliation(None, fatal=True)
                    raise RuntimeError("VENUE_FILL_LEDGER_DIVERGENCE") from exc
                try:
                    if view.side == "BUY":
                        self._book.preflight_buy_fill_batch(
                            view.client_order_id, fills,
                            expected_order=(view.symbol, view.qty,
                                            view.limit_price, view.stop_price))
                    else:
                        self._book.preflight_sell_fill_batch(
                            fills, allow_halted=True)
                except ValueError as exc:
                    self._book.finish_reconciliation(None, fatal=True)
                    raise RuntimeError("VENUE_FILL_BOOK_DIVERGENCE") from exc
            for fill in fills:
                self._record_fill(view, fill, now)
                view = self._ledger.get(view.client_order_id)
            if (venue.status == "CANCELLED" and view.status
                    in ("ACKED", "PARTIALLY_FILLED", "CANCEL_PENDING")):
                # The ledger forbids ACKED->CANCELLED directly; land the
                # in-flight cancel first, then the terminal state.
                if view.status != "CANCEL_PENDING":
                    view = self._ledger.request_cancel(view.client_order_id,
                                                       now=now)
                terminal = self._ledger.mark_cancelled(view.client_order_id, now=now)
                self._release_venue_terminal_reservation(terminal)
                actions.append(f"CANCELLED:{view.client_order_id}")
            elif venue.status == "FILLED" and view.status != "FILLED":
                raise RuntimeError("VENUE_LEDGER_DIVERGENCE")
            elif venue.status == "REJECTED":
                terminal = self._ledger.mark_rejected(view.client_order_id,
                                                       "VENUE_REJECTED", now=now)
                self._release_venue_terminal_reservation(terminal)
                actions.append(f"REJECTED:{view.client_order_id}")
            elif venue.status == "EXPIRED":
                terminal = self._ledger.mark_expired(view.client_order_id, now=now)
                self._release_venue_terminal_reservation(terminal)
                actions.append(f"EXPIRED:{view.client_order_id}")
        return tuple(actions)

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

    def _release_proven_local_cancellation(self, view):
        # A terminal ledger receipt is necessary, but contradictory venue
        # or book evidence still forbids release.
        try:
            receipt = self._ledger.local_cancellation_receipt(view.client_order_id)
            if (receipt != view
                    or self._adapter.order_by_client(view.client_order_id) is not None):
                raise RuntimeError("LOCAL_CANCEL_DIVERGENCE")
            self._book.cancel_remaining(
                view.client_order_id,
                expected_unfilled_order=(view.symbol, view.qty,
                                         view.limit_price, view.stop_price))
        except (ValueError, RuntimeError):
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _recover_local_cancellation_holds(self):
        """Recover only proven unsent local cancellations after a crash."""
        pending = {ident for ident, _sym, _qty, _value
                   in self._book.snapshot().pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if (view.client_order_id in pending and view.side == "BUY"
                    and view.status == "CANCELLED"):
                self._recover_local_cancellation_hold(view)

    def _recover_local_cancellation_hold(self, view):
        try:
            receipt = self._ledger.local_cancellation_receipt(view.client_order_id)
        except (ValueError, RuntimeError):
            self._book.finish_reconciliation(None, fatal=True)
            raise
        if receipt is not None:
            self._release_proven_local_cancellation(view)

    def _recover_unfilled_venue_terminal_holds(self):
        """Recover a terminal ledger commit followed by a failed book release.

        Only acknowledged BUYs with zero fills and a positive matching
        simulated terminal receipt qualify. Partial fills and dispatch
        rejections without a venue ID require separate recovery.
        """
        pending = {ident for ident, _sym, _qty, _value
                   in self._book.snapshot().pending}
        if not pending:
            return
        for view in self._ledger.orders():
            if (view.client_order_id in pending and view.side == "BUY"
                    and view.status in ("CANCELLED", "REJECTED", "EXPIRED")
                    and view.broker_order_id is not None and view.filled == 0):
                self._recover_unfilled_venue_terminal_hold(view)

    def _release_venue_terminal_reservation(self, view):
        # First release and restart recovery must use the same receipt gate.
        # Partial-fill settlement and unacknowledged dispatch rejection are
        # separate lifecycle paths and are not certified by this change.
        if view.side == "BUY" and view.filled == 0:
            self._recover_unfilled_venue_terminal_hold(view)
        else:
            self._release_reservation(view)

    def _require_unfilled_venue_terminal_evidence(self, view, status):
        # Check both venue identities and the persisted ledger before any
        # zero-fill terminal release. Missing history is never proof.
        try:
            current = self._ledger.get(view.client_order_id)
            venue = (self._adapter.order_status(view.broker_order_id)
                     if view.broker_order_id else None)
            by_client = self._adapter.order_by_client(view.client_order_id)
            if (current != view or view.side != "BUY"
                    or status not in ("CANCELLED", "REJECTED", "EXPIRED")
                    or view.broker_order_id is None or view.filled != 0
                    or venue is None or by_client != venue
                    or venue.broker_order_id != view.broker_order_id
                    or venue.client_order_id != view.client_order_id
                    or venue.symbol != view.symbol or venue.side != view.side
                    or venue.qty != view.qty or venue.limit_price != view.limit_price
                    or venue.status != status or venue.filled != 0
                    or venue.avg_fill_price is not None
                    or self._ledger.fills(view.client_order_id)
                    or self._adapter.fills(view.broker_order_id)):
                raise RuntimeError("VENUE_TERMINAL_HOLD_DIVERGENCE")
        except (ValueError, RuntimeError):
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _recover_unfilled_venue_terminal_hold(self, view):
        self._require_unfilled_venue_terminal_evidence(view, view.status)
        # The same transaction checks book identity and zero recorded
        # fills/fees. Replaying a matching already-released hold is safe.
        try:
            self._book.cancel_remaining(
                view.client_order_id,
                expected_unfilled_order=(view.symbol, view.qty,
                                         view.limit_price, view.stop_price))
        except (ValueError, RuntimeError):
            self._book.finish_reconciliation(None, fatal=True)
            raise

    def _require_sell_receipts(self):
        """Quarantine SELL ledger/book divergence, including working orders.

        This is containment, not automatic SELL recovery. Without a durable
        settlement sequence, replay may change basis retirement chronology.
        Partial fills also affect available shares: a cached CLEAN certificate
        cannot establish that those shares have been retired from the book.
        This scan is not a shared transaction or dispatch fence.
        """
        try:
            for view in self._ledger.orders():
                if view.side != "SELL":
                    continue
                receipts = self._ledger.fills(view.client_order_id)
                if (sum(fill.qty for fill in receipts) != view.filled
                        or (receipts and not self._book.has_exact_sell_receipts(
                            view.symbol, receipts))):
                    if view.status in ("FILLED", "CANCELLED", "REJECTED", "EXPIRED"):
                        raise RuntimeError("TERMINAL_SELL_BOOK_DIVERGENCE")
                    raise RuntimeError("OPEN_SELL_BOOK_DIVERGENCE")
        except (ValueError, RuntimeError):
            self._book.finish_reconciliation(None, fatal=True)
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
            venue = (self._adapter.order_status(view.broker_order_id)
                     if view.broker_order_id else None)
            # Both simulated lookup indexes must corroborate terminal
            # identity before a previously executed receipt may be booked.
            # This is not authentication or a cross-store writer fence.
            by_client = self._adapter.order_by_client(view.client_order_id)
            if (not isinstance(venue, BrokerOrderView) or by_client != venue
                    or venue.status != "FILLED"
                    or venue.broker_order_id != view.broker_order_id
                    or venue.client_order_id != view.client_order_id
                    or venue.symbol != view.symbol or venue.side != view.side
                    or venue.qty != view.qty or venue.filled != view.qty
                    or venue.limit_price != view.limit_price):
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("TERMINAL_BUY_ORDER_DIVERGENCE")
            recorded = self._ledger.fills(view.client_order_id)
            asserted = self._adapter.fills(view.broker_order_id)
            by_id = {fill.fill_id: fill for fill in asserted}
            if (len(by_id) != len(asserted) or len(by_id) != len(recorded)
                    or not recorded or sum(f.qty for f in recorded) != view.qty):
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("TERMINAL_BUY_FILL_DIVERGENCE")
            for receipt in recorded:
                fill = by_id.get(receipt.fill_id)
                if (fill is None or fill.client_order_id != view.client_order_id
                        or fill.broker_order_id != view.broker_order_id
                        or fill.symbol != view.symbol or fill.side != view.side
                        or fill.qty != receipt.qty or fill.price != receipt.price
                        or fill.fee != receipt.fee
                        or not _aware(fill.occurred_at)
                        or fill.occurred_at.astimezone(timezone.utc)
                           != receipt.occurred_at.astimezone(timezone.utc)):
                    self._book.finish_reconciliation(None, fatal=True)
                    raise RuntimeError("TERMINAL_BUY_FILL_DIVERGENCE")
            # Apply all matched receipts in one book transaction. An
            # interrupted later receipt must not leave a partially replayed
            # terminal batch. The permanent halt remains a settlement veto.
            try:
                self._book._recover_terminal_buy_fill_batch(
                    view.client_order_id, recorded,
                    expected_order=(view.symbol, view.qty, view.limit_price,
                                    view.stop_price))
            except ValueError as exc:
                if str(exc) == "TERMINAL_BUY_RESERVATION_DIVERGENCE":
                    # The failed book write rolled back. Latch the existing
                    # reconciliation guard so subsequent dispatch is denied.
                    self._book.finish_reconciliation(None, fatal=True)
                raise

    def _require_venue_order_identity(self, view, venue, *,
                                      expected_broker_id, reason):
        """Check immutable asserted venue terms before ACK/settlement writes.

        The local adapter is not an authenticated or durable venue. Matching
        observations do not establish a cross-store lock or fill completeness.
        """
        if (not isinstance(venue, BrokerOrderView)
                or not isinstance(venue.broker_order_id, str)
                or not venue.broker_order_id
                or (expected_broker_id is not None
                    and venue.broker_order_id != expected_broker_id)
                or venue.client_order_id != view.client_order_id
                or venue.symbol != view.symbol or venue.side != view.side
                or type(venue.qty) is not int or venue.qty != view.qty
                or not _money(venue.limit_price)
                or venue.limit_price != view.limit_price):
            self._book.finish_reconciliation(None, fatal=True)
            raise RuntimeError(reason)

    def _require_fill_batch_identity(self, view, fills):
        """Reject foreign or repeated receipts before applying any batch fill.

        This is an identity preflight, not proof of venue authenticity,
        cross-store atomicity, or completeness of a fill history.
        """
        seen = set()
        for fill in fills:
            if (not isinstance(fill.fill_id, str) or not fill.fill_id
                    or fill.fill_id in seen
                    or view.broker_order_id is None
                    or fill.broker_order_id != view.broker_order_id
                    or fill.client_order_id != view.client_order_id
                    or fill.symbol != view.symbol or fill.side != view.side):
                self._book.finish_reconciliation(None, fatal=True)
                raise RuntimeError("VENUE_FILL_IDENTITY_DIVERGENCE")
            seen.add(fill.fill_id)

    def _record_fill(self, view, fill, now):
        """Record a venue fill in ledger then book; both dedupe by fill id."""
        self._ledger.record_fill(view.client_order_id, fill.fill_id, fill.qty,
                                 fill.price, fee=fill.fee,
                                 occurred_at=fill.occurred_at, now=now)
        if view.side == "BUY":
            self._book.record_hypothetical_fill(view.client_order_id,
                                                fill.fill_id, fill.qty,
                                                fill.price, fee=fill.fee)
        else:
            self._book.record_hypothetical_sell(fill.fill_id, fill.symbol,
                                                fill.qty, fill.price,
                                                fee=fill.fee, allow_halted=True)
