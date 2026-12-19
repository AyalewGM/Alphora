"""End-to-end paper order-manager flow, idempotency and crash-recovery tests."""
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from alphora.broker.base import DispatchAck, DispatchRequest, FillEvent
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import (EntryCandidate, EntryPlan, ExitPlan, propose_entry,
                              verified_entry_observation)
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
KEY = "a" * 64


def at(seconds=0):
    return T0 + timedelta(seconds=seconds)


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.book = OfflineReservations(root / "book.sqlite",
                                        session_id="2026-11-02")
        self.ledger = OrderLedger(root / "orders.sqlite",
                                  session_id="2026-11-02")
        self.venue = PaperBrokerAdapter()
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)

    def tearDown(self):
        self.book.close()
        self.ledger.close()
        self.tmp.cleanup()

    def reopen(self):
        self.book.close()
        self.ledger.close()
        root = Path(self.tmp.name)
        self.book = OfflineReservations(root / "book.sqlite",
                                        session_id="2026-11-02")
        self.ledger = OrderLedger(root / "orders.sqlite",
                                  session_id="2026-11-02")
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)

    def account(self, **changes):
        base = PaperAccount(D("100000"), D("100000"),
                            self.book.snapshot().cash, D("0"), "2026-11-02")
        return replace(base, **changes)

    def entry(self, key=KEY, qty="100", price="50", stop="48", symbol="SPY"):
        proposal = BuyProposal(symbol, D(qty), D(price), D(stop))
        return EntryPlan(True, "PAPER_BUY_ALLOWED", proposal, key)

    def recon(self, at_time=None):
        return reconcile(self.book, self.ledger, self.venue,
                         at=at_time or at())

    def test_manager_requires_paper_components_and_matching_session(self):
        class FakeAdapter:
            mode = "live"
        with self.assertRaisesRegex(ValueError, "REAL_TRADING_DISABLED"):
            PaperOrderManager(book=self.book, ledger=self.ledger,
                              adapter=FakeAdapter())
        with self.assertRaisesRegex(ValueError, "SESSION_MISMATCH"):
            other = OrderLedger(Path(self.tmp.name) / "o2.sqlite",
                                session_id="2026-11-03")
            try:
                PaperOrderManager(book=self.book, ledger=other,
                                  adapter=self.venue)
            finally:
                other.close()

    def test_legacy_manager_rejects_combined_store_and_cross_wired_handles(self):
        root = Path(self.tmp.name)
        combined_ledger = OrderLedger(root / "book.sqlite",
                                      session_id="2026-11-02")
        self.addCleanup(combined_ledger.close)
        other_book = OfflineReservations(root / "other_book.sqlite",
                                         session_id="2026-11-02")
        self.addCleanup(other_book.close)
        for book, ledger in ((self.book, combined_ledger),
                             (self.book, self.ledger),
                             (other_book, combined_ledger)):
            with self.subTest(book=book, ledger=ledger):
                with self.assertRaisesRegex(
                        ValueError, "LEGACY_MANAGER_COMBINED_STORE_UNSUPPORTED"):
                    PaperOrderManager(book=book, ledger=ledger,
                                      adapter=self.venue)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(len(combined_ledger.orders()), 0)
        self.assertEqual(len(self.venue.open_orders()), 0)

    def test_existing_legacy_manager_rejects_later_combined_schema(self):
        recon = self.recon()
        account = self.account()
        combined_ledger = OrderLedger(Path(self.tmp.name) / "book.sqlite",
                                      session_id="2026-11-02")
        self.addCleanup(combined_ledger.close)
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.account_snapshot(), self.venue.open_orders())
        calls = (
            lambda: self.mgr.execute_entry(self.entry(), account, recon=recon,
                                           now=at(), reconciled=True),
            lambda: self.mgr.execute_exit(None, symbol="SPY",
                                          limit_price=D("50"), recon=recon,
                                          now=at()),
            lambda: self.mgr.cancel(KEY, now=at()),
            lambda: self.mgr.advance({"SPY": D("50")}, at=at()),
            lambda: self.mgr.expire_session(at=at()),
            lambda: self.mgr.sync(now=at()),
        )
        for call in calls:
            with self.assertRaisesRegex(
                    ValueError, "LEGACY_MANAGER_COMBINED_STORE_UNSUPPORTED"):
                call()
            self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                              self.venue.account_snapshot(),
                              self.venue.open_orders()), before)

    def test_checkpoint_bearing_legacy_advance_preserves_working_orders(self):
        from unittest.mock import patch

        order = self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        self.assertEqual(order.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        for db in (self.book._db, self.ledger._db):
            for name in ("session_equity_marks", "book_equity_enrollment"):
                with self.subTest(name=name, book=db is self.book._db):
                    db.execute(f"CREATE TABLE {name}(dummy INTEGER)")
                    try:
                        before = (self.book._raw_transaction_rows(),
                                  self.ledger._transaction_rows(),
                                  self.venue.account_snapshot(),
                                  self.venue.open_orders())
                        with patch.object(self.venue, "advance",
                                          wraps=self.venue.advance) as advance:
                            with self.assertRaisesRegex(
                                    ValueError, "LEGACY_CHECKPOINT_DISPATCH_UNSUPPORTED"):
                                self.mgr.advance({"SPY": D("49")}, at=at(1))
                            advance.assert_not_called()
                        self.assertEqual((self.book._raw_transaction_rows(),
                                          self.ledger._transaction_rows(),
                                          self.venue.account_snapshot(),
                                          self.venue.open_orders()), before)
                        self.assertEqual(self.venue.fills(order.broker_order_id), ())
                        self.assertEqual(self.ledger.get(KEY), order)
                    finally:
                        db.execute(f"DROP TABLE {name}")

        # Existing protective cancellation remains possible on a split store
        # with a checkpoint marker: it must not generate a fresh fill.
        self.ledger._db.execute("CREATE TABLE book_equity_enrollment(dummy INTEGER)")
        self.assertEqual(self.mgr.cancel(KEY, now=at(2)).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.venue.fills(order.broker_order_id), ())

    def test_entry_end_to_end_book_ledger_venue_consistent(self):
        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(view.broker_order_id, "paper-00000001")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        events = self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.assertEqual(len(events), 1)
        done = self.ledger.get(KEY)
        self.assertEqual((done.status, done.filled), ("FILLED", 100))
        book = self.book.snapshot()
        self.assertEqual(book.cash, D("95100"))
        self.assertEqual(book.reserved_cash, D(0))
        self.assertEqual(book.positions, (("SPY", 100, D("4900")),))
        snap = self.venue.account_snapshot()
        self.assertEqual(snap.cash, D("95100"))
        venue_pos = self.venue.positions()
        self.assertEqual(venue_pos[0].qty, 100)
        self.assertEqual(venue_pos[0].avg_price, D("49"))

    def test_entry_retry_is_idempotent_through_dispatch(self):
        plan = self.entry()
        first = self.mgr.execute_entry(plan, self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        again = self.mgr.execute_entry(plan, self.account(),
                                       recon=self.recon(at(1)), now=at(1),
                                       reconciled=True)
        self.assertEqual(first, again)
        self.assertEqual(len(self.venue.open_orders()), 1)
        self.assertEqual(len(self.ledger.orders()), 1)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))

    def test_legacy_semantic_entry_collision_never_reaches_paper_venue(self):
        original = self.entry(qty="20", price="50", stop="49")
        first = self.mgr.execute_entry(original, self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        self.assertEqual(first.status, "ACKED")
        before_book = self.book.snapshot()
        before_ledger = self.ledger.orders()
        before_venue = self.venue.open_orders()
        # Same order terms, a different ID (as generated from alternate
        # timestamp/Decimal spellings by the historical decision hash).
        alias = self.entry("b" * 64, qty="20", price="50.00", stop="49.00")
        with self.assertRaisesRegex(ValueError, "AMBIGUOUS_LEGACY_ENTRY_INTENT"):
            self.mgr.execute_entry(alias, self.account(),
                                   recon=self.recon(at(1)), now=at(1),
                                   reconciled=True)
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_ledger)
        self.assertEqual(self.venue.open_orders(), before_venue)
        self.reopen()
        with self.assertRaisesRegex(ValueError, "AMBIGUOUS_LEGACY_ENTRY_INTENT"):
            self.mgr.execute_entry(alias, self.account(),
                                   recon=self.recon(at(2)), now=at(2),
                                   reconciled=True)
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_ledger)
        self.assertEqual(self.venue.open_orders(), before_venue)

    def test_entry_observation_witness_is_bound_to_existing_key(self):
        source = EntryCandidate(
            "SPY", D("50"), D("40"), at(), "WATCHLIST", "VERIFIED",
            D("50"), "SPY", True)
        def plan(candidate, now):
            return propose_entry(
                self.account(), candidate, as_of=now,
                expected_session_id="2026-11-02", reserved_cash=D(0),
                reconciled=True)
        original = plan(source, at())
        alias = plan(replace(source, observed_at=at().astimezone(
            ZoneInfo("America/New_York"))), at())
        later = plan(replace(source, observed_at=at(60)), at(60))
        for p in (original, alias, later):
            self.assertTrue(p.permitted)
        witness = lambda p: verified_entry_observation(
            p, expected_session_id="2026-11-02")
        self.assertNotEqual(original.intent_key, alias.intent_key)
        self.assertEqual(witness(original), witness(alias))
        self.assertEqual(witness(original), at())
        self.assertEqual(witness(later), at(60))
        self.assertIsNone(witness(self.entry()))
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders())
        for forged in (replace(original, observed_at=at(60)),
                       replace(original, observed_at=at().replace(tzinfo=None)),
                       replace(original, intent_key="b" * 64)):
            with self.subTest(forged=forged):
                with self.assertRaisesRegex(ValueError, "INVALID_ENTRY_OBSERVATION"):
                    self.mgr.execute_entry(
                        forged, self.account(), recon=self.recon(), now=at(),
                        reconciled=True)
                self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                                  self.venue.open_orders()), before)

    def _witnessed_age_plan(self, observation):
        source = EntryCandidate(
            "SPY", D("50"), D("40"), observation, "WATCHLIST", "VERIFIED",
            D("50"), "SPY", True)
        plan = propose_entry(
            self.account(), source, as_of=observation,
            expected_session_id="2026-11-02", reserved_cash=D(0),
            reconciled=True)
        self.assertTrue(plan.permitted)
        self.assertEqual(plan.proposal.quantity, D("50"))
        return plan

    def _assert_witness_age_rejected(self, plan, now):
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        with self.assertRaisesRegex(ValueError, "STALE_OR_FUTURE_DATA"):
            self.mgr.execute_entry(plan, self.account(), recon=self.recon(now),
                                   now=now, reconciled=True)
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.account_snapshot()),
                         before)

    def test_first_witnessed_entry_rejects_stale_plan(self):
        self._assert_witness_age_rejected(self._witnessed_age_plan(at()), at(121))

    def test_first_witnessed_entry_rejects_future_plan(self):
        self._assert_witness_age_rejected(self._witnessed_age_plan(at(1)), at())

    def test_witnessed_entry_allows_exact_age_ceiling(self):
        plan = self._witnessed_age_plan(
            at().astimezone(ZoneInfo("America/New_York")))
        view = self.mgr.execute_entry(
            plan, self.account(), recon=self.recon(at(120)), now=at(120),
            reconciled=True)
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("2500"))
        self.assertEqual(len(self.venue.open_orders()), 1)

    def test_stale_witnessed_created_retry_preserves_hold(self):
        plan = self._witnessed_age_plan(at())
        key = plan.intent_key
        self.book.reserve_buy(key, self.account(), plan.proposal, reconciled=True)
        self.ledger.create(key, symbol="SPY", side="BUY", qty=50,
                           limit_price=D("50"), stop_price=D("40"), now=at())
        self.reopen()
        self._assert_witness_age_rejected(plan, at(121))
        self.assertEqual(self.book.snapshot().reserved_cash, D("2500"))
        self.assertEqual(self.ledger.get(key).status, "CREATED")
        self.assertEqual(len(self.venue.open_orders()), 0)

    def test_generated_quote_aliases_do_not_duplicate_paper_dispatch(self):
        # The historical entry hash uses raw timestamp/Decimal spellings.
        # Plan all three encodings against the SAME pre-reservation snapshot:
        # both independently fit the 10% cap, so an allocation veto alone
        # cannot demonstrate cross-encoding replay safety.
        source = EntryCandidate(
            "SPY", D("50"), D("40"), at(), "WATCHLIST", "VERIFIED",
            D("50"), "SPY", True)
        variants = (
            source,
            replace(source, observed_at=at().astimezone(
                ZoneInfo("America/New_York"))),
            replace(source, price=D("50.00"), ask=D("50.00"),
                    stop_price=D("40.00")),
        )
        def make_plan(candidate):
            plan = propose_entry(
                self.account(), candidate, as_of=at(),
                expected_session_id="2026-11-02", reserved_cash=D(0),
                reconciled=True)
            self.assertTrue(plan.permitted)
            self.assertEqual(plan.proposal.quantity, D("50"))
            return plan
        original, *aliases = (make_plan(candidate) for candidate in variants)
        self.assertTrue(all(p.proposal == original.proposal for p in aliases))
        first = self.mgr.execute_entry(
            original, self.account(), recon=self.recon(), now=at(),
            reconciled=True)
        self.assertEqual(first.status, "ACKED")
        before_book = self.book.snapshot()
        before_ledger = self.ledger.orders()
        before_venue = self.venue.open_orders()
        self.assertEqual(before_book.reserved_cash, D("2500"))
        # A future canonical key may match the original, in which case
        # normal exact-ID replay is appropriate. With legacy distinct IDs,
        # the book must quarantine the ambiguity before venue dispatch.
        for restart in (False, True):
            if restart:
                self.reopen()
            for alias in aliases:
                if alias.intent_key == original.intent_key:
                    self.assertEqual(
                        self.mgr.execute_entry(
                            alias, self.account(), recon=self.recon(at(2)),
                            now=at(2), reconciled=True),
                        first)
                else:
                    with self.assertRaisesRegex(
                            ValueError, "AMBIGUOUS_LEGACY_ENTRY_INTENT"):
                        self.mgr.execute_entry(
                            alias, self.account(), recon=self.recon(at(2)),
                            now=at(2), reconciled=True)
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_ledger)
                self.assertEqual(self.venue.open_orders(), before_venue)

    def test_entry_venue_reject_releases_reservation(self):
        class RejectingVenue(PaperBrokerAdapter):
            def dispatch(self, req, *, client_order_id):
                return DispatchAck(client_order_id, None, False,
                                   "INSUFFICIENT_CASH")
        venue = RejectingVenue()
        mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                adapter=venue)
        plan = self.entry(qty="200")
        view = mgr.execute_entry(plan, self.account(), recon=self.recon(),
                                 now=at(), reconciled=True)
        self.assertEqual((view.status, view.terminal_reason),
                         ("REJECTED", "INSUFFICIENT_CASH"))
        book = self.book.snapshot()
        self.assertEqual(book.reserved_cash, D(0))
        self.assertEqual(book.pending, ())
        # A terminal rejected intent cannot be silently resubmitted.
        with self.assertRaisesRegex(ValueError, "CANCELLED_INTENT_ID"):
            mgr.execute_entry(plan, self.account(), recon=self.recon(at(1)),
                              now=at(1), reconciled=True)

    def test_dispatch_refusal_witness_precedes_release_and_survives_interruption(self):
        from unittest.mock import patch
        refusal = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        with patch.object(self.venue, "dispatch", return_value=refusal), \
                patch.object(self.book, "cancel_remaining",
                             side_effect=RuntimeError("interrupted release")):
            with self.assertRaisesRegex(RuntimeError, "interrupted release"):
                self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        rejected = self.ledger.get(KEY)
        self.assertEqual(rejected.status, "REJECTED")
        self.assertEqual(self.ledger.dispatch_refusal_receipt(KEY), rejected)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertEqual(self.ledger.dispatch_refusal_receipt(KEY), rejected)
        # Asserted local refusal is not yet authoritative recovery evidence.
        self.mgr.sync(now=at(1))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.venue.open_orders(), ())

    def _created_for_local_rejection(self):
        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        return self.ledger.create(
            KEY, symbol="SPY", side="BUY", qty=100,
            limit_price=D("50"), stop_price=D("48"), now=at())

    def test_local_reject_after_concurrent_sent_preserves_reservation(self):
        stale = self._created_for_local_rejection()
        other = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                            session_id="2026-11-02")
        try:
            other.mark_sent(KEY, now=at(1))
            with self.assertRaisesRegex(ValueError, "REJECT_STATE_CHANGED"):
                self.mgr._settle_local_reject(stale, "RISK_VETO", at(2))
            self.assertEqual(self.ledger.get(KEY).status, "SENT")
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            self.assertEqual(self.venue.open_orders(), ())
        finally:
            other.close()
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(KEY).status, "SENT")

    def test_local_reject_after_concurrent_ack_preserves_reservation(self):
        stale = self._created_for_local_rejection()
        other = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                            session_id="2026-11-02")
        try:
            second = PaperOrderManager(book=self.book, ledger=other,
                                       adapter=self.venue)
            acked = second._send(stale, now=at(1))
            self.assertEqual(acked.status, "ACKED")
            for view in (stale, acked):
                with self.assertRaisesRegex(ValueError, "REJECT_STATE_CHANGED"):
                    self.mgr._settle_local_reject(view, "RISK_VETO", at(2))
                self.assertEqual(self.ledger.get(KEY), acked)
                self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
                self.assertEqual(len(self.venue.open_orders()), 1)
        finally:
            other.close()

    def test_local_reject_commits_before_releasing_and_blocks_late_send(self):
        created = self._created_for_local_rejection()
        self.mgr._settle_local_reject(created, "RISK_VETO", at(1))
        rejected = self.ledger.get(KEY)
        self.assertEqual((rejected.status, rejected.terminal_reason),
                         ("REJECTED", "RISK_VETO"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        with self.assertRaisesRegex(ValueError, "DISPATCH_STATE_CHANGED"):
            self.mgr._send(created, now=at(2))
        self.assertEqual(self.venue.open_orders(), ())
        self.assertEqual(self.ledger.get(KEY), rejected)

    def test_local_reject_recovers_hold_after_commit_before_release(self):
        from unittest.mock import patch
        created = self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=RuntimeError("simulated crash")):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.mgr._settle_local_reject(created, "RISK_VETO", at(1))
        self.assertEqual(self.ledger.get(KEY).status, "REJECTED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.mgr.sync(now=at(2))
        settled = self.book.snapshot()
        self.assertEqual(settled.cash, D("100000"))
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.available_cash, D("100000"))
        self.assertEqual(settled.positions, ())
        self.assertEqual(self.venue.open_orders(), ())
        self.reopen()
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot(), settled)

    def test_local_rejection_recovery_does_not_release_sent_rejection(self):
        self._created_for_local_rejection()
        self.ledger.mark_sent(KEY, now=at(1))
        self.ledger.mark_rejected(KEY, "VENUE_REJECTED", now=at(2))
        self.reopen()
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertIsNone(self.ledger.local_rejection_receipt(KEY))

    def test_local_rejection_recovery_preserves_mismatched_hold(self):
        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal, reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("47"), now=at())
        self.ledger.mark_rejected(KEY, "RISK_VETO", now=at(1), require_created=True)
        self.reopen()
        with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_local_rejection_recovery_preserves_hold_on_venue_conflict(self):
        self._created_for_local_rejection()
        self.ledger.mark_rejected(KEY, "RISK_VETO", now=at(1), require_created=True)
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        self.reopen()
        with self.assertRaisesRegex(RuntimeError, "LOCAL_REJECTION_DIVERGENCE"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_entry_risk_veto_never_creates_order(self):
        bad = self.entry(stop="44")  # (50-44)*100 = 600 > $500 cap
        with self.assertRaisesRegex(ValueError, "TRADE_RISK_EXCEEDED"):
            self.mgr.execute_entry(bad, self.account(), recon=self.recon(),
                                   now=at(), reconciled=True)
        self.assertIsNone(self.ledger.get(KEY))
        self.assertEqual(self.venue.open_orders(), ())
        self.assertEqual(self.book.snapshot().pending, ())

    def test_direct_entry_rejects_subcent_ticks_before_book_or_ledger_writes(self):
        # The runner enforces cent stops, but a direct PaperOrderManager caller
        # previously reserved cash and journaled an intent before the venue
        # rejected a fractional-cent limit, or accepted a subcent stop.
        initial = self.book.snapshot()
        cases = (
            (self.entry(price="50.001", stop="48"), "INEXACT_PAPER_PRICE"),
            (self.entry(price="50", stop="49.999"), "INEXACT_PAPER_STOP"),
            (self.entry(price="0.02", stop="0.019", qty="100"),
             "INEXACT_PAPER_STOP"),
        )
        for plan, error in cases:
            with self.subTest(error=error, price=str(plan.proposal.price),
                              stop=str(plan.proposal.stop_price)):
                with self.assertRaisesRegex(ValueError, error):
                    self.mgr.execute_entry(plan, self.account(),
                                           recon=self.recon(), now=at(),
                                           reconciled=True)
                self.assertEqual(self.book.snapshot(), initial)
                self.assertEqual(self.ledger.orders(), ())
                self.assertEqual(self.venue.open_orders(), ())
                self.assertEqual(self.venue.positions(), ())
        # Rejected requests cannot poison the next valid intent.
        result = self.mgr.execute_entry(self.entry(), self.account(),
                                        recon=self.recon(), now=at(),
                                        reconciled=True)
        self.assertEqual(result.status, "ACKED")

    def test_entry_unreconciled_or_unpermitted_fails(self):
        with self.assertRaisesRegex(ValueError, "INVALID_OR_UNPERMITTED_PLAN"):
            self.mgr.execute_entry(self.entry(), self.account(),
                                   recon=self.recon(), now=at())
        denied = EntryPlan(False, "STALE_OR_FUTURE_DATA", None, KEY)
        with self.assertRaisesRegex(ValueError, "INVALID_OR_UNPERMITTED_PLAN"):
            self.mgr.execute_entry(denied, self.account(), recon=self.recon(),
                                   now=at(), reconciled=True)
        self.assertEqual(self.ledger.orders(), ())

    def test_warn_recon_blocks_new_entry(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        # Venue fills but the manager has not synced: UNSETTLED_FILLS (WARN).
        self.venue.advance({"SPY": D("50")}, at=at(1))
        warn = self.recon(at(1))
        self.assertEqual(warn.status, "WARN")
        self.assertIn("UNSETTLED_FILLS", {d.kind for d in warn.diffs})
        before = (self.ledger.orders(), self.venue.open_orders())
        with self.assertRaisesRegex(ValueError,
                                    "STALE_OR_UNCLEAN_RECONCILIATION"):
            self.mgr.execute_entry(self.entry("d" * 64, symbol="QQQ"),
                                   self.account(), recon=warn, now=at(1),
                                   reconciled=True)
        self.assertEqual((self.ledger.orders(), self.venue.open_orders()),
                         before)

    def test_own_undelivered_intent_resumes_but_blocks_other_entries(self):
        plan = self.entry()
        # Crash after the hold and ledger record, before dispatch.
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        warn = self.recon(at(1))
        self.assertEqual(warn.status, "WARN")
        with self.assertRaisesRegex(ValueError,
                                    "STALE_OR_UNCLEAN_RECONCILIATION"):
            self.mgr.execute_entry(self.entry("d" * 64, symbol="QQQ"),
                                   self.account(), recon=warn, now=at(1),
                                   reconciled=True)
        view = self.mgr.execute_entry(plan, self.account(), recon=warn,
                                      now=at(1), reconciled=True)
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(self.recon(at(2)).status, "CLEAN")

    def test_entry_requires_fresh_nonfatal_recon(self):
        stale = reconcile(self.book, self.ledger, self.venue,
                          at=at() - timedelta(seconds=200))
        with self.assertRaisesRegex(ValueError, "STALE_OR_UNCLEAN_RECONCILIATION"):
            self.mgr.execute_entry(self.entry(), self.account(), recon=stale,
                                   now=at(), reconciled=True)
        # A fresh CLEAN certificate permits dispatch.
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        # A fatal certificate (here: injected venue order unknown to ledger)
        # blocks any further dispatch.
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                            client_order_id="z" * 64)
        fatal = self.recon(at(1))
        self.assertEqual(fatal.status, "FATAL")
        with self.assertRaisesRegex(ValueError, "STALE_OR_UNCLEAN_RECONCILIATION"):
            self.mgr.execute_entry(self.entry("d" * 64), self.account(),
                                   recon=fatal, now=at(1), reconciled=True)

    def test_fall_back_reconciliation_requires_true_utc_freshness(self):
        # Sunday DST folds are synthetic timestamp controls, not sessions.
        eastern = ZoneInfo("America/New_York")
        stale = datetime(2026, 11, 1, 1, 58, tzinfo=eastern, fold=0)
        later = datetime(2026, 11, 1, 1, 59, tzinfo=eastern, fold=1)
        future = datetime(2026, 11, 1, 1, 0, tzinfo=eastern, fold=1)
        earlier = datetime(2026, 11, 1, 1, 1, tzinfo=eastern, fold=0)
        for observed, decision in ((stale, later), (future, earlier)):
            with self.subTest(observed=observed, decision=decision):
                certificate = replace(self.recon(), checked_at=observed)
                with self.assertRaisesRegex(
                        ValueError, "STALE_OR_UNCLEAN_RECONCILIATION"):
                    self.mgr.execute_entry(self.entry(), self.account(),
                                           recon=certificate, now=decision,
                                           reconciled=True)
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(self.book.snapshot().pending, ())
        # Actual one-minute age across the fold is acceptable to this
        # chronology guard (separate session/business rules still apply).
        valid_mark = datetime(2026, 11, 1, 1, 59, tzinfo=eastern, fold=0)
        valid_now = datetime(2026, 11, 1, 1, 0, tzinfo=eastern, fold=1)
        self.mgr._require_clean_recon(
            replace(self.recon(), checked_at=valid_mark), valid_now, 120)

    def test_entry_blocked_when_book_halted(self):
        self.book.halt()
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.mgr.execute_entry(self.entry(), self.account(),
                                   recon=self.recon(), now=at(),
                                   reconciled=True)
        self.assertIsNone(self.ledger.get(KEY))

    def test_foreign_dispatch_ack_preserves_sent_hold(self):
        from unittest.mock import patch
        bad = DispatchAck("b" * 64, "paper-00000001", True, "ACCEPTED")
        with patch.object(self.venue, "dispatch", return_value=bad):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_IDENTITY_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id), ("SENT", None))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_foreign_dispatch_rejection_preserves_sent_hold(self):
        from unittest.mock import patch
        bad = DispatchAck("b" * 64, None, False, "INSUFFICIENT_CASH")
        with patch.object(self.venue, "dispatch", return_value=bad):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_IDENTITY_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id), ("SENT", None))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_same_key_negative_ack_with_live_order_preserves_hold(self):
        from unittest.mock import patch
        dispatch = self.venue.dispatch

        def accept_then_reject(req, *, client_order_id):
            dispatch(req, client_order_id=client_order_id)
            return DispatchAck(client_order_id, None, False,
                               "INSUFFICIENT_CASH")

        with patch.object(self.venue, "dispatch", side_effect=accept_then_reject):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_REJECTION_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertIsNone(self.ledger.get(KEY).broker_order_id)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertIsNotNone(self.venue.order_by_client(KEY))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_ambiguous_negative_ack_without_lookup_preserves_hold(self):
        from unittest.mock import patch
        bad = DispatchAck(KEY, None, False, "CLIENT_ORDER_ID_CONFLICT")
        with patch.object(self.venue, "dispatch", return_value=bad):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_REJECTION_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(),
                                       recon=self.recon(), now=at(),
                                       reconciled=True)
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_malformed_lost_ack_view_latches_guard(self):
        from unittest.mock import patch
        self.book.reserve_buy(KEY, self.account(), self.entry().proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        before = self.ledger.get(KEY)
        with patch.object(self.venue, "order_by_client", return_value=object()):
            with self.assertRaisesRegex(RuntimeError,
                                        "VENUE_ORDER_IDENTITY_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_lost_ack_rejects_conflicting_order_terms_without_fills(self):
        from unittest.mock import patch
        self.book.reserve_buy(KEY, self.account(), self.entry().proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        genuine = self.venue.order_by_client(KEY)
        self.assertEqual(self.venue.fills(genuine.broker_order_id), ())
        before = self.ledger.get(KEY)
        for change in ({"client_order_id": "b" * 64}, {"symbol": "QQQ"},
                       {"side": "SELL"}, {"qty": 99}, {"limit_price": D("51")},
                       {"broker_order_id": "other-order"}):
            with self.subTest(change=change):
                with patch.object(self.venue, "order_by_client",
                                  return_value=replace(genuine, **change)):
                    with self.assertRaisesRegex(RuntimeError,
                                                "VENUE_ORDER_IDENTITY_DIVERGENCE"):
                        self.mgr.sync(now=at(2))
                self.assertEqual(self.ledger.get(KEY), before)
                self.assertEqual(self.ledger.fills(KEY), ())
                self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_lost_ack_recovers_via_client_key(self):
        # Simulate a crash after dispatch: venue has the order, ledger is SENT.
        proposal = BuyProposal("SPY", D("100"), D("50"), D("48"))
        self.book.reserve_buy(KEY, self.account(), proposal, reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        actions = self.mgr.sync(now=at(2))
        self.assertIn(f"ACKED:{KEY}", actions)
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id),
                         ("ACKED", "paper-00000001"))

    def test_missing_sent_order_retains_hold_and_blocks_cancel(self):
        # Crash or dispatch in flight: absence is not a terminal receipt.
        proposal = BuyProposal("SPY", D("100"), D("50"), D("48"))
        self.book.reserve_buy(KEY, self.account(), proposal, reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        actions = self.mgr.sync(now=at(2))
        self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}", actions)
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
            self.mgr.cancel(KEY, now=at(3))
        self.reopen()
        self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}", self.mgr.sync(now=at(4)))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertIn("LOST_ACK", [d.kind for d in self.recon(at(4)).diffs])

    def test_cached_clean_cannot_bypass_persisted_sent(self):
        cached = self.recon()
        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}", self.mgr.sync(now=at(2)))
        self.reopen()
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders())
        for candidate in (plan, self.entry("d" * 64, symbol="QQQ")):
            with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                self.mgr.execute_entry(candidate, self.account(),
                                       recon=cached, now=at(3), reconciled=True)
            self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                              self.venue.open_orders()), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        # A positive matching acknowledgment clears this SENT slot.
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        self.mgr.sync(now=at(4))
        clean = self.recon(at(4))
        self.assertEqual(clean.status, "CLEAN")
        result = self.mgr.execute_entry(self.entry("d" * 64, symbol="QQQ"),
                                        self.account(), recon=clean,
                                        now=at(5), reconciled=True)
        self.assertEqual(result.status, "ACKED")

    def test_dispatch_slot_checks_other_connection_after_precheck(self):
        from unittest.mock import patch

        other = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                            session_id="2026-11-02")
        original = self.ledger.mark_sent
        key2 = "d" * 64

        def interleave(key, **kwargs):
            # A second writer claims SENT after the early certificate check
            # and first manager's reservation/CREATED commit.
            other.create(key2, symbol="QQQ", side="SELL", qty=1,
                         limit_price=D("50"), now=at())
            other.mark_sent(key2, now=at(), require_dispatch_slot=True)
            return original(key, **kwargs)

        try:
            with patch.object(self.ledger, "mark_sent", side_effect=interleave):
                with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                    self.mgr.execute_entry(self.entry(), self.account(),
                                           recon=self.recon(), now=at(),
                                           reconciled=True)
            self.assertEqual(other.get(key2).status, "SENT")
            self.assertEqual(self.ledger.get(KEY).status, "CREATED")
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            self.assertEqual(self.venue.open_orders(), ())
            with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                other.mark_sent(key2, now=at(1), require_dispatch_slot=True)
        finally:
            other.close()

    def _demonstrate_unfenced_dispatch(self, *, side, guard):
        """Negative control ONLY: reproduce the known admission race.

        The second SQLite handle commits after the last guard check but
        before local venue dispatch. This passing control is NOT evidence
        of safety; replace it with a no-dispatch regression with the fix.
        """
        from unittest.mock import patch

        if side == "SELL":
            self.mgr.execute_entry(self.entry(), self.account(),
                                   recon=self.recon(), now=at(),
                                   reconciled=True)
            self.mgr.advance({"SPY": D("49")}, at=at(1))
            key = "e" * 64
            plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT",
                            D("40"), key, "SPY")
            now = at(2)
        else:
            key = KEY
            now = at()
        clean = self.recon(now)
        self.assertEqual(clean.status, "CLEAN")
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        original = self.mgr._assert_dispatchable
        dispatch = self.venue.dispatch
        committed = []

        def interleave(**kwargs):
            original(**kwargs)
            order = self.ledger.get(key)
            if order is not None and order.status == "SENT":
                self.assertFalse(committed)
                if guard == "CHECKING":
                    self.assertIsNotNone(other.begin_reconciliation())
                else:
                    self.assertTrue(other.finish_reconciliation(None, fatal=True))
                self.assertTrue(other.reconciliation_guarded())
                committed.append(guard)

        def observe_dispatch(request, *, client_order_id):
            self.assertEqual(committed, [guard])
            self.assertTrue(other.reconciliation_guarded())
            self.assertEqual(request.side, side)
            self.assertEqual(client_order_id, key)
            return dispatch(request, client_order_id=client_order_id)

        try:
            with patch.object(self.mgr, "_assert_dispatchable",
                              side_effect=interleave), patch.object(
                    self.venue, "dispatch", side_effect=observe_dispatch) as send:
                if side == "BUY":
                    result = self.mgr.execute_entry(
                        self.entry(), self.account(), recon=clean, now=now,
                        reconciled=True)
                else:
                    result = self.mgr.execute_exit(
                        plan, symbol="SPY", limit_price=D("48"),
                        recon=clean, now=now)
                # Known defect: a new local venue order is admitted even
                # though the competing guard was durably committed first.
                send.assert_called_once()
                self.assertEqual(result.status, "ACKED")
                self.assertIsNotNone(self.venue.order_by_client(key))
            self.reopen()
            self.assertTrue(self.book.reconciliation_guarded())
            self.assertEqual(self.ledger.get(key).status, "ACKED")
        finally:
            other.close()

    def test_known_dispatch_fence_gap_buy_checking(self):
        self._demonstrate_unfenced_dispatch(side="BUY", guard="CHECKING")

    def test_known_dispatch_fence_gap_buy_fatal(self):
        self._demonstrate_unfenced_dispatch(side="BUY", guard="FATAL")

    def test_known_dispatch_fence_gap_sell_checking(self):
        self._demonstrate_unfenced_dispatch(side="SELL", guard="CHECKING")

    def test_known_dispatch_fence_gap_sell_fatal(self):
        self._demonstrate_unfenced_dispatch(side="SELL", guard="FATAL")

    def test_sync_during_dispatch_does_not_release_hold(self):
        from unittest.mock import patch

        dispatch = self.venue.dispatch

        def sync_before_venue_commit(request, *, client_order_id):
            self.assertEqual(self.ledger.get(KEY).status, "SENT")
            self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}",
                          self.mgr.sync(now=at(1)))
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            return dispatch(request, client_order_id=client_order_id)

        with patch.object(self.venue, "dispatch",
                          side_effect=sync_before_venue_commit):
            result = self.mgr.execute_entry(
                self.entry(), self.account(), recon=self.recon(),
                now=at(), reconciled=True)
        self.assertEqual(result.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(len(self.venue.open_orders()), 1)
        self.assertEqual(self.recon(at(2)).status, "CLEAN")
        self.assertEqual(self.mgr.cancel(KEY, now=at(3)).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))

    def test_terminal_fill_recovers_after_book_write_failure(self):
        """An ACKed final fill must settle exactly once after a book fault."""
        from unittest.mock import patch

        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        self.assertEqual(view.status, "ACKED")
        before = self.book.snapshot()
        # Inject the failure at the second persistence boundary only.
        # Keep the simulated venue alive, as in the existing reopen fixture.
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.venue.account_snapshot().cash, D("95100"))

        self.reopen()
        self.mgr.sync(now=at(2))
        settled = self.book.snapshot()
        self.assertEqual(settled.cash, D("95100"))
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.positions, (("SPY", 100, D("4900")),))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_terminal_buy_batch_recovery_rolls_back_later_receipt(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        # The current simulator fills in one event. Split the same economic
        # fill into two synthetic receipts to exercise the recovery boundary.
        first = replace(receipt, qty=40)
        second = replace(receipt, fill_id="second-terminal-buy", qty=60)
        for fill in (first, second):
            self.ledger.record_fill(
                KEY, fill.fill_id, fill.qty, fill.price, fee=fill.fee,
                occurred_at=fill.occurred_at, now=at(1))
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        before = self.book.snapshot()
        prior_receipts = self.ledger.fills(KEY)
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute("""CREATE TRIGGER fail_second_terminal_buy
                    BEFORE INSERT ON hypothetical_fills
                    WHEN NEW.id='second-terminal-buy'
                    BEGIN SELECT RAISE(ABORT, 'INJECTED_SECOND_RECEIPT'); END""")
        with patch.object(self.venue, "fills", return_value=(first, second)):
            with self.assertRaisesRegex(sqlite3.IntegrityError,
                                        "INJECTED_SECOND_RECEIPT"):
                self.mgr.sync(now=at(2))
            self.reopen()
            self.assertEqual(self.book.snapshot(), before)
            self.assertEqual(self.ledger.fills(KEY), prior_receipts)
            with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM hypothetical_fills").fetchone(), (0,))
                with db:
                    db.execute("DROP TRIGGER fail_second_terminal_buy")
            self.mgr.sync(now=at(3))
            settled = self.book.snapshot()
            self.assertEqual(settled.cash, D("95100"))
            self.assertEqual(settled.reserved_cash, D(0))
            self.assertEqual(settled.positions, (("SPY", 100, D("4900")),))
            self.reopen()
            self.mgr.sync(now=at(4))
            self.assertEqual(self.book.snapshot(), settled)
            self.assertEqual(self.ledger.fills(KEY), prior_receipts)

    def test_terminal_buy_recovery_rejects_conflicting_venue_receipt(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        before = self.book.snapshot()
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        view = self.ledger.get(KEY)
        receipt, = self.venue.fills(view.broker_order_id)
        self.reopen()
        with patch.object(self.venue, "fills",
                          return_value=(replace(receipt, price=D("48.99")),)):
            with self.assertRaisesRegex(RuntimeError, "TERMINAL_BUY_FILL_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_terminal_buy_recovery_requires_both_venue_order_indexes(self):
        from unittest.mock import patch

        cached = self.recon()
        self.assertEqual(cached.status, "CLEAN")
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=cached, now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.reopen()
        before = self.book.snapshot()
        ledger_before = self.ledger.fills(KEY)
        venue_before = self.venue.account_snapshot()
        actual = self.venue.order_by_client(KEY)
        self.assertEqual(actual.status, "FILLED")
        # Another handle acquired CHECKING before the mismatch. Its older
        # CLEAN completion must not clear the later FATAL.
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        self.addCleanup(other.close)
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        for inconsistent in (None, replace(actual, limit_price=D("51"))):
            with self.subTest(inconsistent=inconsistent):
                with patch.object(self.venue, "order_by_client",
                                  return_value=inconsistent):
                    with self.assertRaisesRegex(RuntimeError,
                                                "TERMINAL_BUY_ORDER_DIVERGENCE"):
                        self.mgr.sync(now=at(2))
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.ledger.fills(KEY), ledger_before)
                self.assertEqual(self.venue.account_snapshot(), venue_before)
                self.reopen()
                self.assertTrue(self.book.reconciliation_guarded())
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            other.finish_reconciliation(token, fatal=False)
        self.assertTrue(other.reconciliation_guarded())
        # Exact receipts may repair accounting via existing replay but
        # must not release quarantine or authorize new orders.
        self.mgr.sync(now=at(3))
        settled = self.book.snapshot()
        self.assertEqual(settled.cash, D("95100"))
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.positions, (("SPY", 100, D("4900")),))
        self.mgr.sync(now=at(4))
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(self.ledger.fills(KEY), ledger_before)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertTrue(self.book.snapshot().halted)
        orders = self.ledger.orders()
        exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("1"),
                             "c" * 64, "SPY")
        with patch.object(self.venue, "dispatch", wraps=self.venue.dispatch) as dispatch:
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                self.mgr.execute_entry(self.entry(key="b" * 64), self.account(),
                                       recon=cached, now=at(4), reconciled=True)
            with self.assertRaisesRegex(ValueError, "PAPER_RECONCILIATION_GUARDED"):
                self.mgr.execute_exit(exit_plan, symbol="SPY", limit_price=D("49"),
                                      recon=cached, now=at(4))
            dispatch.assert_not_called()
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(self.venue.account_snapshot(), venue_before)

    def _assert_terminal_buy_reservation_divergence(self, field, value):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        # A structurally valid but contradictory durable reservation.
        self.assertIn(field, ("symbol", "qty", "limit_price", "stop_price"))
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute(f"UPDATE buy_intents SET {field}=? WHERE id=?",
                           (value, KEY))
        self.reopen()
        before = self.book.snapshot()
        self.assertFalse(before.halted)
        with self.assertRaisesRegex(ValueError, "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_terminal_buy_recovery_rejects_wrong_book_symbol(self):
        self._assert_terminal_buy_reservation_divergence("symbol", "QQQ")

    def test_terminal_buy_recovery_rejects_wrong_book_quantity(self):
        self._assert_terminal_buy_reservation_divergence("qty", 101)

    def test_terminal_buy_recovery_rejects_wrong_book_limit(self):
        self._assert_terminal_buy_reservation_divergence("limit_price", "51")

    def test_terminal_buy_recovery_rejects_wrong_book_stop(self):
        self._assert_terminal_buy_reservation_divergence("stop_price", "47")

    def test_terminal_buy_recovery_retains_loss_halt(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.book.halt()
        self.reopen()
        before = self.book.snapshot()
        self.assertTrue(before.halted)
        # Deliberately retains the existing fail-closed bookkeeping veto.
        # Post-halt settlement needs its own reviewed receipt capability.
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_restart_reopens_book_and_ledger_then_syncs(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        self.mgr.advance({"SPY": D("49.50")}, at=at(1))
        before = self.ledger.get(KEY)
        book_before = self.book.snapshot()
        self.reopen()
        self.assertEqual(self.ledger.get(KEY), before)
        self.assertEqual(self.book.snapshot(), book_before)
        self.assertEqual(self.mgr.sync(now=at(2)), ())  # fully settled

    def test_exit_end_to_end_credits_proceeds(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("60"),
                             "b" * 64, "SPY")
        view = self.mgr.execute_exit(exit_plan, symbol="SPY",
                                     limit_price=D("50"),
                                     recon=self.recon(at(2)), now=at(2))
        self.assertEqual(view.status, "ACKED")
        # A second exit intent beyond unreserved shares is refused.
        over = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("50"), "c" * 64, "SPY")
        with self.assertRaisesRegex(ValueError, "INSUFFICIENT_POSITION"):
            self.mgr.execute_exit(over, symbol="SPY", limit_price=D("50"),
                                  recon=self.recon(at(3)), now=at(3))
        self.mgr.advance({"SPY": D("51")}, at=at(4))
        done = self.ledger.get("b" * 64)
        self.assertEqual((done.status, done.filled), ("FILLED", 60))
        book = self.book.snapshot()
        self.assertEqual(book.cash, D("95100") + D("60") * D("51"))
        self.assertEqual(book.positions, (("SPY", 40, D("1960")),))
        venue_pos = self.venue.positions()
        self.assertEqual(venue_pos[0].qty, 40)
        self.reopen()
        self.assertEqual(self.mgr.sync(now=at(5)), ())
        self.assertEqual(self.book.snapshot(), book)
        self.assertFalse(self.book.reconciliation_guarded())

    def test_exit_fee_shortfall_veto_precedes_durable_intent(self):
        from unittest.mock import patch

        self.venue = PaperBrokerAdapter(fee_per_order=D("100"))
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True,
                               fee_budget=D("100"))
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.assertEqual(self.recon(at(2)).status, "CLEAN")
        self.book.halt()
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("1"),
                        "b" * 64, "SPY")
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.account_snapshot(), self.venue.positions(),
                  self.venue.open_orders())
        with patch.object(self.venue, "dispatch", wraps=self.venue.dispatch) as dispatch:
            # A zero caller fee budget cannot override the actual $100 fee.
            with self.assertRaisesRegex(ValueError, "SELL_FEE_HOLD_UNSUPPORTED_BY_BOOK"):
                self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("99.99"),
                                      recon=self.recon(at(2)), now=at(2),
                                      fee_budget=D(0))
            dispatch.assert_not_called()
        self.assertIsNone(self.ledger.get(plan.intent_key))
        self.assertEqual(before, (self.book.snapshot(), self.ledger.orders(),
                                  self.venue.account_snapshot(), self.venue.positions(),
                                  self.venue.open_orders()))
        self.reopen()
        # Unknown fee capability is not permission to dispatch.
        with patch.object(self.venue, "require_sell_proceeds_fund_fee", None):
            with self.assertRaisesRegex(ValueError, "UNVERIFIED_SELL_FEE_FUNDING"):
                self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("100"),
                                      recon=self.recon(at(2)), now=at(2))
        self.assertIsNone(self.ledger.get(plan.intent_key))
        # Exact zero net proceeds need no cash hold and remain a valid
        # reduce-only exit while the persistent daily-loss halt is set.
        view = self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("100"),
                                     recon=self.recon(at(2)), now=at(2))
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(self.recon(at(2)).status, "CLEAN")
        self.mgr.advance({"SPY": D("100")}, at=at(3))
        self.assertEqual(self.ledger.get(plan.intent_key).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, before[0].cash)
        self.assertEqual(self.venue.account_snapshot().cash, before[0].cash)
        self.assertEqual(self.book.snapshot().positions[0][1], 99)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.recon(at(3)).status, "CLEAN")

    def test_sync_preflights_sell_fee_before_any_batch_write(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        key = "b" * 64
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("100"),
                        key, "SPY")
        self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                              recon=self.recon(at(2)), now=at(2))
        receipt, = self.venue.advance({"SPY": D("50")}, at=at(3))
        first = replace(receipt, qty=40, fee=D(0))
        second = replace(receipt, fill_id="second-sell", qty=60,
                         fee=D("3000.01"))
        before = self.book.snapshot()
        with patch.object(self.venue, "fills", return_value=(first, second)):
            with self.assertRaisesRegex(RuntimeError, "VENUE_FILL_BOOK_DIVERGENCE"):
                self.mgr.sync(now=at(4))
        self.assertEqual(self.ledger.fills(key), ())
        self.assertEqual(self.ledger.get(key).status, "ACKED")
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_sell_book_preflight_rolls_back_and_allows_exact_replay(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("100"),
                        "b" * 64, "SPY")
        self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                              recon=self.recon(at(2)), now=at(2))
        receipt, = self.venue.advance({"SPY": D("50")}, at=at(3))
        first = replace(receipt, qty=40, fee=D(0))
        second = replace(receipt, fill_id="second-sell", qty=60, fee=D("1"))
        before = self.book.snapshot()
        self.book.preflight_sell_fill_batch((first, second))
        self.assertEqual(self.book.snapshot(), before)
        self.book.record_hypothetical_sell(first.fill_id, first.symbol,
                                           first.qty, first.price, fee=first.fee)
        partial = self.book.snapshot()
        self.book.preflight_sell_fill_batch((first, second))
        self.assertEqual(self.book.snapshot(), partial)
        self.reopen()
        self.assertEqual(self.book.snapshot(), partial)
        self.book.record_hypothetical_sell(second.fill_id, second.symbol,
                                           second.qty, second.price, fee=second.fee)
        self.assertEqual(self.book.snapshot().cash, D("100099"))
        self.assertEqual(self.book.snapshot().positions, ())

    def _interrupt_terminal_sell_book_write(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        key = "b" * 64
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("100"),
                        key, "SPY")
        self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                              recon=self.recon(at(2)), now=at(2))
        cached = self.recon(at(2))
        self.assertEqual(cached.status, "CLEAN")
        before = self.book.snapshot()
        receipt, = self.venue.advance({"SPY": D("50")}, at=at(3))
        with patch.object(self.book, "record_hypothetical_sell",
                          side_effect=RuntimeError("INJECTED_BOOK_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_FAILURE"):
                self.mgr.sync(now=at(3))
        self.assertEqual(self.ledger.get(key).status, "FILLED")
        self.assertEqual(self.book.snapshot(), before)
        self.reopen()
        return receipt, before, cached

    def test_terminal_sell_missing_receipt_quarantines_sync_after_reopen(self):
        _receipt, before, _cached = self._interrupt_terminal_sell_book_write()
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError,
                                        "TERMINAL_SELL_BOOK_DIVERGENCE"):
                self.mgr.sync(now=at(4))
            self.assertEqual(self.book.snapshot(), replace(before, halted=True))
            self.reopen()
            self.assertTrue(self.book.reconciliation_guarded())

    def test_terminal_sell_missing_receipt_vetoes_cached_clean_exit(self):
        _receipt, before, cached = self._interrupt_terminal_sell_book_write()
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("10"),
                        "c" * 64, "SPY")
        orders = self.ledger.orders()
        with self.assertRaisesRegex(RuntimeError,
                                    "TERMINAL_SELL_BOOK_DIVERGENCE"):
            self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                                  recon=cached, now=at(4))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_terminal_sell_conflicting_book_receipt_is_not_replayed(self):
        receipt, _before, _cached = self._interrupt_terminal_sell_book_write()
        self.book.record_hypothetical_sell(
            receipt.fill_id, receipt.symbol, receipt.qty, receipt.price,
            fee=receipt.fee + D("1"))
        before = self.book.snapshot()
        with self.assertRaisesRegex(RuntimeError,
                                    "TERMINAL_SELL_BOOK_DIVERGENCE"):
            self.mgr.sync(now=at(4))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertTrue(self.book.reconciliation_guarded())

    def _synthetic_partial_sell_ledger_ahead(self, *, cancel_pending=False,
                                             booked=False):
        # The current local venue does not generate partial fills. Model a
        # prospective partial receipt directly in the ledger, with a CLEAN
        # certificate predating that receipt. No venue fill is manufactured.
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        key = "b" * 64
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("100"),
                        key, "SPY")
        self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                              recon=self.recon(at(2)), now=at(2))
        cached = self.recon(at(2))
        self.assertEqual(cached.status, "CLEAN")
        self.ledger.record_fill(key, "synthetic-partial-sell", 40, D("50"),
                                fee=D("1"), occurred_at=at(3), now=at(3))
        if booked:
            self.book.record_hypothetical_sell("synthetic-partial-sell",
                                                "SPY", 40, D("50"), fee=D("1"))
        if cancel_pending:
            self.ledger.request_cancel(key, now=at(3))
        self.assertEqual(self.ledger.get(key).status,
                         "CANCEL_PENDING" if cancel_pending else "PARTIALLY_FILLED")
        before = self.book.snapshot()
        self.reopen()
        return cached, before

    def test_partial_sell_missing_receipt_vetoes_cached_clean_exit(self):
        cached, before = self._synthetic_partial_sell_ledger_ahead()
        plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("40"),
                        "c" * 64, "SPY")
        orders = self.ledger.orders()
        with self.assertRaisesRegex(RuntimeError, "OPEN_SELL_BOOK_DIVERGENCE"):
            self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                                  recon=cached, now=at(4))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_cancel_pending_sell_missing_receipt_quarantines_sync(self):
        _cached, before = self._synthetic_partial_sell_ledger_ahead(
            cancel_pending=True)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "OPEN_SELL_BOOK_DIVERGENCE"):
                self.mgr.sync(now=at(4))
            self.assertEqual(self.book.snapshot(), replace(before, halted=True))
            self.reopen()
            self.assertTrue(self.book.reconciliation_guarded())

    def test_exact_partial_sell_receipt_passes_receipt_gate(self):
        cached, before = self._synthetic_partial_sell_ledger_ahead(booked=True)
        # This tests the receipt gate only, not venue reconciliation or
        # authorization to dispatch against synthetic venue history.
        self.mgr._require_clean_recon(cached, at(4), 120)
        self.assertEqual(self.book.snapshot(), before)
        self.assertFalse(self.book.reconciliation_guarded())

    def test_direct_exit_rejects_subcent_limit_before_ledger_write(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        before_book = self.book.snapshot()
        before_ledger = self.ledger.orders()
        before_venue = self.venue.positions()
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("30"),
                        "b" * 64, "SPY")
        with self.assertRaisesRegex(ValueError, "INEXACT_PAPER_PRICE"):
            self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("48.001"),
                                  recon=self.recon(at(2)), now=at(2))
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_ledger)
        self.assertEqual(self.venue.positions(), before_venue)
        self.assertEqual(self.venue.open_orders(), ())
        self.assertIsNone(self.ledger.get("b" * 64))
        accepted = self.mgr.execute_exit(plan, symbol="SPY",
                                         limit_price=D("48.00"),
                                         recon=self.recon(at(2)), now=at(2))
        self.assertEqual(accepted.status, "ACKED")

    def test_daily_loss_halt_allows_only_reducing_sell(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.book.halt()  # stand-in for a persisted daily-loss shutdown
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.mgr.execute_entry(self.entry("c" * 64), self.account(),
                                   recon=self.recon(at(2)), now=at(2),
                                   reconciled=True)
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("40"),
                        "e" * 64, "SPY")
        view = self.mgr.execute_exit(plan, symbol="SPY",
                                     limit_price=D("48"),
                                     recon=self.recon(at(2)), now=at(2))
        self.assertEqual(view.status, "ACKED")
        self.mgr.advance({"SPY": D("48")}, at=at(3))
        snapshot = self.book.snapshot()
        self.assertTrue(snapshot.halted)
        self.assertEqual(snapshot.positions, (("SPY", 60, D("2940")),))
        self.assertEqual(snapshot.cash, D("97020"))

    def test_loss_halt_unfilled_buy_cancel_recovery_allows_protective_sell(self):
        """Supervised zero-fill cancellation, not a post-halt BUY fill bypass."""
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        # Admit both distinct-symbol orders while the book is still flat.
        # A new BUY after any holding exists needs a trusted mark receipt;
        # the test must not bypass that production risk veto.
        pending_key = "b" * 64
        pending = self.mgr.execute_entry(
            self.entry(pending_key, symbol="QQQ"), self.account(),
            recon=self.recon(at(1)), now=at(1), reconciled=True)
        self.assertEqual(pending.status, "ACKED")
        flat = self.book.snapshot()
        self.assertEqual(flat.positions, ())
        self.assertEqual(flat.cash, D("100000"))
        self.assertEqual(flat.reserved_cash, D("10000"))
        fills = self.mgr.advance({"SPY": D("49"), "QQQ": D("51")}, at=at(2))
        self.assertEqual(len(fills), 1)
        self.assertEqual((self.ledger.get(KEY).status, self.ledger.get(KEY).filled),
                         ("FILLED", 100))
        self.assertEqual((self.ledger.get(pending_key).status,
                          self.ledger.get(pending_key).filled), ("ACKED", 0))
        self.assertEqual(self.mgr.advance(
            {"SPY": D("29"), "QQQ": D("51")}, at=at(3)), ())
        self.assertEqual(self.recon(at(3)).status, "CLEAN")
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("95100"))
        self.assertEqual(before.positions, (("SPY", 100, D("4900")),))
        self.assertEqual(before.reserved_cash, D("5000"))
        equity = before.cash + D("29") * 100
        self.assertEqual(equity, D("98000"))
        halted = self.book.observe_daily_loss(
            self.account(equity=equity, day_pnl=equity-D("100000")),
            reconciled=True)
        self.assertTrue(halted.halted)
        # Simulate interruption after the venue and order ledger record an
        # unfilled cancellation but before the book releases its cash hold.
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("CANCEL_RELEASE_INTERRUPTED")):
            with self.assertRaisesRegex(OSError, "CANCEL_RELEASE_INTERRUPTED"):
                self.mgr.cancel(pending_key, now=at(4))
        self.assertEqual(self.book.snapshot(), halted)
        cancelled = self.ledger.get(pending_key)
        self.assertEqual((cancelled.status, cancelled.filled), ("CANCELLED", 0))
        self.assertEqual(self.venue.fills(pending.broker_order_id), ())
        # Only book/ledger are reopened: the local venue remains in memory.
        self.reopen()
        self.mgr.sync(now=at(5))
        after = self.book.snapshot()
        self.assertTrue(after.halted)
        self.assertEqual(after.reserved_cash, D(0))
        self.assertEqual(after.cash, before.cash)
        self.assertEqual(after.positions, before.positions)
        self.mgr.cancel(pending_key, now=at(5))
        self.assertEqual(self.book.snapshot(), after)
        self.assertEqual(self.recon(at(5)).status, "CLEAN")
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.mgr.execute_entry(self.entry("c" * 64),
                                   self.account(equity=equity,
                                                day_pnl=equity-D("100000")),
                                   recon=self.recon(at(5)), now=at(5),
                                   reconciled=True)
        self.assertIsNone(self.ledger.get("c" * 64))
        exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("40"),
                             "e" * 64, "SPY")
        self.mgr.execute_exit(exit_plan, symbol="SPY", limit_price=D("29"),
                              recon=self.recon(at(5)), now=at(5))
        self.mgr.advance({"SPY": D("29")}, at=at(6))
        final = self.book.snapshot()
        self.assertTrue(final.halted)
        self.assertEqual(final.cash, D("96260"))
        self.assertEqual(final.positions, (("SPY", 60, D("2940")),))
        self.assertEqual(final.reserved_cash, D(0))
        self.assertEqual(self.recon(at(6)).status, "CLEAN")
        self.reopen()
        self.mgr.sync(now=at(7))
        self.assertEqual(self.book.snapshot(), final)

    def test_manual_halt_file_blocks_reducing_sell(self):
        from alphora.killswitch import KillSwitch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        switch = KillSwitch(book=self.book, adapter=self.venue,
                            halt_file=Path(self.tmp.name) / "manual-halt.json")
        switch.kill("operator emergency", now=at(2))
        mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                adapter=self.venue, killswitch=switch)
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("40"),
                        "e" * 64, "SPY")
        with self.assertRaisesRegex(ValueError, "KILL_SWITCH_ENGAGED"):
            mgr.execute_exit(plan, symbol="SPY", limit_price=D("48"),
                             recon=self.recon(at(3)), now=at(3))
        self.assertIsNone(self.ledger.get("e" * 64))

    def test_exit_plan_symbol_must_match_execution_symbol(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        for plan_symbol in ("QQQ", None):
            plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("10"),
                            "b" * 64, plan_symbol)
            with self.assertRaisesRegex(ValueError, "INVALID_OR_UNACTIONABLE_PLAN"):
                self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                                      recon=self.recon(at(2)), now=at(2))
            self.assertIsNone(self.ledger.get("b" * 64))

    def test_exit_without_position_fails(self):
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("10"),
                        "b" * 64, "SPY")
        with self.assertRaisesRegex(ValueError, "INSUFFICIENT_POSITION"):
            self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("45"),
                                  recon=self.recon(), now=at())
        self.assertIsNone(self.ledger.get("b" * 64))

    def test_created_cancel_racing_dispatch_retains_reserved_cash(self):
        """Reuse the #102 interleaving on current main, without its stack."""
        from unittest.mock import patch

        plan = self.entry(qty="50", stop="40")
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=50,
                           limit_price=D("50"), stop_price=D("40"), now=at())
        request_cancel = self.ledger.request_cancel

        def dispatch_then_cancel(client_order_id, *, now, **kwargs):
            ack = self.mgr.execute_entry(
                plan, self.account(), recon=self.recon(at(1)),
                now=at(1), reconciled=True)
            self.assertEqual(ack.status, "ACKED")
            return request_cancel(client_order_id, now=now, **kwargs)

        with patch.object(self.ledger, "request_cancel",
                          side_effect=dispatch_then_cancel):
            with self.assertRaisesRegex(ValueError, "CANCEL_STATE_CHANGED"):
                self.mgr.cancel(KEY, now=at(2))
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("2500"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(len(self.venue.open_orders()), 1)
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D("2500"))
        self.assertEqual(self.mgr.cancel(KEY, now=at(3)).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.venue.open_orders(), ())

    def test_created_cancel_racing_sent_retains_reserved_cash(self):
        from unittest.mock import patch

        plan = self.entry(qty="50", stop="40")
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=50,
                           limit_price=D("50"), stop_price=D("40"), now=at())
        request_cancel = self.ledger.request_cancel

        def sent_then_cancel(client_order_id, *, now, **kwargs):
            self.ledger.mark_sent(KEY, now=at(1))
            return request_cancel(client_order_id, now=now, **kwargs)

        with patch.object(self.ledger, "request_cancel",
                          side_effect=sent_then_cancel):
            with self.assertRaisesRegex(ValueError, "CANCEL_STATE_CHANGED"):
                self.mgr.cancel(KEY, now=at(2))
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("2500"))

    def test_created_cancel_releases_only_after_local_terminal_commit(self):
        plan = self.entry(qty="50", stop="40")
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=50,
                           limit_price=D("50"), stop_price=D("40"), now=at())
        result = self.mgr.cancel(KEY, now=at(1))
        self.assertEqual(result.status, "CANCELLED")
        self.assertIsNone(result.broker_order_id)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertIsNone(self.venue.order_by_client(KEY))
        self.assertEqual(self.mgr.cancel(KEY, now=at(2)), result)

    def test_local_cancel_recovers_hold_after_commit_before_release(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("injected interruption")):
            with self.assertRaisesRegex(OSError, "injected interruption"):
                self.mgr.cancel(KEY, now=at(1))
        cancelled = self.ledger.get(KEY)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY), cancelled)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.mgr.sync(now=at(2))
        settled = self.book.snapshot()
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.cash, D("100000"))
        self.assertEqual(settled.positions, ())
        self.assertEqual(self.ledger.get(KEY), cancelled)
        self.assertIsNone(self.venue.order_by_client(KEY))
        self.reopen()
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(self.recon(at(3)).status, "CLEAN")

    def test_local_cancel_retry_recovers_hold_without_sync(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("injected interruption")):
            with self.assertRaisesRegex(OSError, "injected interruption"):
                self.mgr.cancel(KEY, now=at(1))
        cancelled = self.ledger.get(KEY)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertEqual(self.mgr.cancel(KEY, now=at(2)), cancelled)
        settled = self.book.snapshot()
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.cash, D("100000"))
        self.assertEqual(settled.positions, ())
        self.reopen()
        self.assertEqual(self.mgr.cancel(KEY, now=at(3)), cancelled)
        self.assertEqual(self.book.snapshot(), settled)

    def test_local_cancel_retry_does_not_release_ambiguous_sent(self):
        self._created_for_local_rejection()
        self.ledger.mark_sent(KEY, now=at(1))
        self.ledger.mark_cancelled(KEY, now=at(2), confirmed_absent=True)
        self.reopen()
        self.assertEqual(self.mgr.cancel(KEY, now=at(3)).status, "CANCELLED")
        self.assertIsNone(self.ledger.local_cancellation_receipt(KEY))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))

    def test_local_cancel_retry_preserves_hold_on_venue_conflict(self):
        self._created_for_local_rejection()
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        self.reopen()
        with self.assertRaisesRegex(RuntimeError, "LOCAL_CANCEL_DIVERGENCE"):
            self.mgr.cancel(KEY, now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_local_cancel_recovery_excludes_sent_absence(self):
        self._created_for_local_rejection()
        self.ledger.mark_sent(KEY, now=at(1))
        self.ledger.mark_cancelled(KEY, now=at(2), confirmed_absent=True)
        self.reopen()
        self.mgr.sync(now=at(3))
        self.assertIsNone(self.ledger.local_cancellation_receipt(KEY))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))

    def test_local_cancel_recovery_preserves_mismatched_hold(self):
        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal, reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("47"), now=at())
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        self.reopen()
        with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_local_cancel_recovery_preserves_hold_on_venue_conflict(self):
        self._created_for_local_rejection()
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        self.reopen()
        with self.assertRaisesRegex(RuntimeError, "LOCAL_CANCEL_DIVERGENCE"):
            self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_cancel_order_venue_path_releases_reservation(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        view = self.mgr.cancel(KEY, now=at(1))
        self.assertEqual(view.status, "CANCELLED")
        self.assertEqual(self.venue.order_status("paper-00000001").status,
                         "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.mgr.cancel(KEY, now=at(2)).status,
                         "CANCELLED")

    def test_expire_session_settles_and_releases(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        expired = self.mgr.expire_session(at=at(100))
        self.assertEqual(expired, ("paper-00000001",))
        self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))

    def _interrupt_unfilled_venue_terminal_release(self, status):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("SIMULATED_INTERRUPTION")):
            with self.assertRaisesRegex(OSError, "SIMULATED_INTERRUPTION"):
                if status == "CANCELLED":
                    self.mgr.cancel(KEY, now=at(1))
                else:
                    self.mgr.expire_session(at=at(1))
        self.assertEqual(self.ledger.get(KEY).status, status)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()

    def test_venue_cancel_terminal_hold_recovers_on_sync(self):
        self._interrupt_unfilled_venue_terminal_release("CANCELLED")
        self.mgr.sync(now=at(2))
        settled = self.book.snapshot()
        self.assertEqual(settled.reserved_cash, D(0))
        self.assertEqual(settled.cash, D("100000"))
        self.assertEqual(settled.positions, ())
        self.reopen()
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot(), settled)

    def test_venue_expiry_terminal_hold_recovers_on_sync(self):
        self._interrupt_unfilled_venue_terminal_release("EXPIRED")
        self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_venue_cancel_terminal_hold_recovers_on_direct_retry(self):
        self._interrupt_unfilled_venue_terminal_release("CANCELLED")
        self.assertEqual(self.mgr.cancel(KEY, now=at(2)).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_venue_terminal_hold_missing_evidence_preserves_cash(self):
        from unittest.mock import patch
        self._interrupt_unfilled_venue_terminal_release("CANCELLED")
        with patch.object(self.venue, "order_status", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)
        self.reopen()
        self.assertTrue(self.book.snapshot().halted)

    def test_venue_terminal_hold_conflicting_identity_preserves_cash(self):
        from unittest.mock import patch
        self._interrupt_unfilled_venue_terminal_release("EXPIRED")
        venue = self.venue.order_by_client(KEY)
        wrong = replace(venue, qty=venue.qty + 1)
        with patch.object(self.venue, "order_status", return_value=wrong), \
                patch.object(self.venue, "order_by_client", return_value=wrong):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_initial_venue_cancel_wrong_quantity_preserves_hold(self):
        from unittest.mock import patch
        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(), reconciled=True)
        self.venue.cancel(view.broker_order_id)
        wrong = replace(self.venue.order_by_client(KEY), qty=view.qty + 1)
        with patch.object(self.venue, "order_status", return_value=wrong), \
                patch.object(self.venue, "order_by_client", return_value=wrong):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY), view)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def test_initial_venue_expiry_disagreeing_lookup_preserves_hold(self):
        from unittest.mock import patch
        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(), reconciled=True)
        self.venue.expire_session(at=at(1))
        with patch.object(self.venue, "order_by_client", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY), view)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        self.assertTrue(self.book.snapshot().halted)

    def test_initial_zero_fill_terminal_conflicting_fill_does_not_settle(self):
        from unittest.mock import patch
        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(), reconciled=True)
        self.venue.cancel(view.broker_order_id)
        fill = FillEvent("f" * 64, view.broker_order_id, KEY, "SPY", "BUY",
                         10, D("49"), D("1"), at(1))
        with patch.object(self.venue, "fills", return_value=(fill,)):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY), view)
        self.assertEqual(self.ledger.fills(KEY), ())
        snap = self.book.snapshot()
        self.assertEqual(snap.cash, D("100000"))
        self.assertEqual(snap.reserved_cash, D("5000"))
        self.assertEqual(snap.positions, ())
        self.assertTrue(snap.halted)

    def test_initial_zero_fill_terminal_changed_receipt_retains_hold(self):
        from unittest.mock import patch
        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(), reconciled=True)
        self.venue.cancel(view.broker_order_id)
        fill = FillEvent("f" * 64, view.broker_order_id, KEY, "SPY", "BUY",
                         10, D("49"), D("1"), at(1))
        with patch.object(self.venue, "fills", side_effect=[(), (fill,)]):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.ledger.fills(KEY), ())
        snap = self.book.snapshot()
        self.assertEqual(snap.cash, D("100000"))
        self.assertEqual(snap.reserved_cash, D("5000"))
        self.assertEqual(snap.positions, ())
        self.assertTrue(snap.halted)

    def test_initial_venue_rejection_wrong_book_identity_preserves_hold(self):
        from unittest.mock import patch
        self.book.reserve_buy(KEY, self.account(), self.entry().proposal,
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("47"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        ack = self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                                  client_order_id=KEY)
        self.ledger.mark_acked(KEY, ack.broker_order_id, now=at(1))
        terminal = replace(self.venue.order_by_client(KEY), status="REJECTED")
        with patch.object(self.venue, "order_status", return_value=terminal), \
                patch.object(self.venue, "order_by_client", return_value=terminal):
            with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY).status, "REJECTED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.snapshot().halted)

    def _assert_foreign_fill_batch_rejected(self, field=None, value=None):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        before = self.book.snapshot()
        # A correct receipt first must not be written if a later receipt
        # belongs to another order or duplicates an ID in the same batch.
        invalid = receipt if field is None else replace(
            receipt, fill_id="other-fill", **{field: value})
        with patch.object(self.venue, "fills", return_value=(receipt, invalid)):
            with self.assertRaisesRegex(RuntimeError, "VENUE_FILL_IDENTITY_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertTrue(self.book.reconciliation_guarded())
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_sync_rejects_foreign_fill_client_before_any_batch_write(self):
        self._assert_foreign_fill_batch_rejected("client_order_id", "b" * 64)

    def test_sync_rejects_foreign_fill_venue_before_any_batch_write(self):
        self._assert_foreign_fill_batch_rejected("broker_order_id", "paper-other")

    def test_sync_rejects_foreign_fill_symbol_before_any_batch_write(self):
        self._assert_foreign_fill_batch_rejected("symbol", "QQQ")

    def test_sync_rejects_foreign_fill_side_before_any_batch_write(self):
        self._assert_foreign_fill_batch_rejected("side", "SELL")

    def test_sync_rejects_duplicate_fill_id_before_any_batch_write(self):
        self._assert_foreign_fill_batch_rejected()

    def _assert_invalid_fill_economics_rejected(
            self, *, reason="VENUE_FILL_LEDGER_DIVERGENCE", **changes):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        first = replace(receipt, qty=40, fee=D(0))
        second = replace(receipt, fill_id="second-fill", qty=60, fee=D(0))
        second = replace(second, **changes)
        before = self.book.snapshot()
        with patch.object(self.venue, "fills", return_value=(first, second)):
            with self.assertRaisesRegex(RuntimeError, reason):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_sync_preflights_aggregate_fill_quantity(self):
        self._assert_invalid_fill_economics_rejected(qty=70)

    def test_sync_preflights_fill_limit_price(self):
        self._assert_invalid_fill_economics_rejected(price=D("51"))

    def test_sync_preflights_invalid_fill_fee(self):
        self._assert_invalid_fill_economics_rejected(fee=D("-1"))

    def test_sync_preflights_cumulative_buy_fee_budget(self):
        self._assert_invalid_fill_economics_rejected(
            reason="VENUE_FILL_BOOK_DIVERGENCE", fee=D("0.01"))

    def test_sync_preflights_buy_stop_boundary(self):
        self._assert_invalid_fill_economics_rejected(
            reason="VENUE_FILL_BOOK_DIVERGENCE", price=D("48"))

    def test_buy_book_preflight_rolls_back_success_and_replay(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        first = replace(receipt, qty=40, fee=D(0))
        second = replace(receipt, fill_id="second-fill", qty=60, fee=D(0))
        order = ("SPY", 100, D("50"), D("48"))
        before = self.book.snapshot()
        self.book.preflight_buy_fill_batch(KEY, (first, second),
                                           expected_order=order)
        self.assertEqual(self.book.snapshot(), before)
        self.book.record_hypothetical_fill(KEY, first.fill_id, first.qty,
                                           first.price, fee=first.fee)
        partial = self.book.snapshot()
        self.book.preflight_buy_fill_batch(KEY, (first, second),
                                           expected_order=order)
        self.assertEqual(self.book.snapshot(), partial)
        self.reopen()
        self.assertEqual(self.book.snapshot(), partial)
        self.book.record_hypothetical_fill(KEY, second.fill_id, second.qty,
                                           second.price, fee=second.fee)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))

    def test_sync_preflights_conflicting_persisted_fill(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        old = replace(receipt, qty=10, fee=D(0))
        self.ledger.record_fill(KEY, old.fill_id, old.qty, old.price,
                                fee=old.fee, occurred_at=old.occurred_at, now=at(1))
        self.book.record_hypothetical_fill(KEY, old.fill_id, old.qty, old.price,
                                           fee=old.fee)
        new = replace(receipt, fill_id="new-fill", qty=40, fee=D(0))
        before = self.book.snapshot()
        prior = self.ledger.fills(KEY)
        # Exact replay plus new quantity is admissible in the ledger snapshot.
        self.ledger.preflight_fill_batch(KEY, (new, old))
        self.assertEqual(self.ledger.fills(KEY), prior)
        conflict = replace(old, price=D("48"))
        with patch.object(self.venue, "fills", return_value=(new, conflict)):
            with self.assertRaisesRegex(RuntimeError, "VENUE_FILL_LEDGER_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.fills(KEY), prior)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())

    def test_sync_is_idempotent_and_reports_once(self):
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(),
                               reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.assertEqual(self.mgr.sync(now=at(2)), ())
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        book = self.book.snapshot()
        self.assertEqual(book.cash, D("95100"))

    def test_no_execution_vocabulary_on_manager(self):
        for banned in ("submit_order", "place_order", "cancel_order",
                       "create_order", "close_position"):
            self.assertFalse(hasattr(self.mgr, banned), banned)


if __name__ == "__main__":
    unittest.main()
