"""End-to-end paper order-manager flow, idempotency and crash-recovery tests."""
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from alphora.broker.base import DispatchAck, DispatchRequest
from alphora.broker.manager import (PaperOrderManager,
                                    LocalCancellationReceiptGuardPersistenceError,
                                    VenueInspectionGuardPersistenceError)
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

    def test_snapshot_bound_entry_refuses_changed_book_before_ledger_or_venue(self):
        original = self.book.snapshot()
        account = self.account()
        certificate = self.recon()
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        try:
            other.reserve_buy("competing", account,
                              BuyProposal("QQQ", D("1"), D("50"), D("48")),
                              reconciled=True)
            changed = other.snapshot()
            self.assertEqual(original.cash, changed.cash)
            with self.assertRaisesRegex(
                    ValueError, "^STALE_RECONCILED_BOOK_SNAPSHOT$"):
                self.mgr.execute_entry(self.entry(), account, recon=certificate,
                                       now=at(), reconciled=True,
                                       expected_snapshot=original)
            self.assertEqual(self.book.snapshot(), changed)
            self.assertEqual(self.ledger.orders(), ())
            self.assertEqual(self.venue.open_orders(), ())
        finally:
            other.close()

    def test_changed_post_reservation_snapshot_refuses_before_sent_claim(self):
        from unittest.mock import patch

        account = self.account()
        original = self.book.snapshot()
        certificate = self.recon()
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        create = self.ledger.create

        def interleave(*args, **kwargs):
            view = create(*args, **kwargs)
            other.reserve_buy("competing", account,
                              BuyProposal("QQQ", D("1"), D("50"), D("48")),
                              reconciled=True)
            return view

        try:
            with patch.object(self.ledger, "create", side_effect=interleave):
                with self.assertRaisesRegex(
                        ValueError, "^STALE_POST_RESERVATION_SNAPSHOT$"):
                    self.mgr.execute_entry(
                        self.entry(), account, recon=certificate, now=at(),
                        reconciled=True, expected_snapshot=original)
            self.assertEqual(self.ledger.get(KEY).status, "CREATED")
            self.assertEqual(self.book.snapshot().reserved_cash, D("5050"))
            self.assertEqual(self.book.snapshot().cash, D("100000"))
            self.assertEqual(self.venue.open_orders(), ())
            self.reopen()
            self.assertEqual(self.ledger.get(KEY).status, "CREATED")
            self.assertEqual(self.book.snapshot().reserved_cash, D("5050"))
            self.assertEqual(self.venue.open_orders(), ())
        finally:
            other.close()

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

    def test_entry_unproven_venue_refusal_retains_reservation(self):
        class RejectingVenue(PaperBrokerAdapter):
            def dispatch(self, req, *, client_order_id):
                return DispatchAck(client_order_id, None, False,
                                   "INSUFFICIENT_CASH")
        venue = RejectingVenue()
        mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                adapter=venue)
        plan = self.entry(qty="200")
        with self.assertRaisesRegex(RuntimeError, "UNPROVEN_DISPATCH_REFUSAL"):
            mgr.execute_entry(plan, self.account(), recon=self.recon(),
                              now=at(), reconciled=True)
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("SENT", None, 0))
        book = self.book.snapshot()
        self.assertEqual(book.reserved_cash, D("10000"))
        self.assertEqual(book.cash, D("100000"))
        self.assertEqual(len(book.pending), 1)
        self.assertTrue(self.book.reconciliation_guarded())
        # An unresolved SENT intent cannot be silently resubmitted.
        with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
            mgr._send(view, now=at(1))

    def test_negative_ack_mismatched_hold_preserves_cash(self):
        from unittest.mock import patch

        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal,
                              reconciled=True)
        created = self.ledger.create(
            KEY, symbol="SPY", side="BUY", qty=100,
            limit_price=D("50"), stop_price=D("47"), now=at())
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        with patch.object(self.venue, "dispatch", return_value=bad):
            with self.assertRaisesRegex(
                    RuntimeError, "UNPROVEN_DISPATCH_REFUSAL"):
                self.mgr._send(created, now=at(1))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertIsNone(self.ledger.local_rejection_receipt(KEY))

    def test_negative_ack_concurrent_ledger_ack_is_not_rejected(self):
        from unittest.mock import patch

        created = self._created_for_local_rejection()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        real_dispatch = self.venue.dispatch

        def concurrent_ack(client_order_id):
            ack = real_dispatch(
                DispatchRequest("SPY", "BUY", 100, D("50")),
                client_order_id=client_order_id)
            self.ledger.mark_acked(client_order_id, ack.broker_order_id,
                                   now=at(1))
            return None  # stale observation at the refusal read boundary

        with patch.object(self.venue, "dispatch", return_value=bad), \
                patch.object(self.venue, "order_by_client", side_effect=concurrent_ack):
            with self.assertRaisesRegex(ValueError, "REJECT_STATE_CHANGED"):
                self.mgr._send(created, now=at(1))
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self._assert_quarantined_late_acceptance_recovery()

    def test_negative_ack_never_attempts_unproven_release(self):
        from unittest.mock import patch

        created = self._created_for_local_rejection()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        with patch.object(self.venue, "dispatch", return_value=bad), \
                patch.object(self.book, "cancel_remaining",
                             side_effect=RuntimeError("release interrupted")) as release:
            with self.assertRaisesRegex(RuntimeError, "UNPROVEN_DISPATCH_REFUSAL"):
                self.mgr._send(created, now=at(1))
            release.assert_not_called()
        self.reopen()
        with patch.object(self.venue, "dispatch") as dispatch:
            self.mgr.sync(now=at(2))
            dispatch.assert_not_called()
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertIsNone(self.ledger.local_rejection_receipt(KEY))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_negative_ack_stale_absence_keeps_late_acceptance_discoverable(self):
        from unittest.mock import patch

        created = self._created_for_local_rejection()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        real_dispatch = self.venue.dispatch

        def accept_without_ledger_ack(client_order_id):
            real_dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                          client_order_id=client_order_id)
            return None  # stale absence, with ledger still SENT

        with patch.object(self.venue, "dispatch", return_value=bad), \
                patch.object(self.venue, "order_by_client",
                             side_effect=accept_without_ledger_ack):
            with self.assertRaisesRegex(RuntimeError, "UNPROVEN_DISPATCH_REFUSAL"):
                self.mgr._send(created, now=at(1))
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self._assert_quarantined_late_acceptance_recovery()

    def test_negative_ack_acceptance_after_absence_remains_recoverable(self):
        from unittest.mock import patch

        created = self._created_for_local_rejection()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        with patch.object(self.venue, "dispatch", return_value=bad):
            with self.assertRaisesRegex(RuntimeError, "UNPROVEN_DISPATCH_REFUSAL"):
                self.mgr._send(created, now=at(1))
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        # Model a late local venue acceptance after the final absence read;
        # no manager redispatch occurs.
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        self._assert_quarantined_late_acceptance_recovery()

    def _assert_quarantined_late_acceptance_recovery(self):
        """Test discovery separately from settlement of incurred receipts."""
        from unittest.mock import patch

        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch") as dispatch, \
                patch.object(self.venue, "advance",
                             wraps=self.venue.advance) as advance:
            # An accepted but unfilled order is discoverable, not permission
            # to generate a new fill while the book is quarantined.
            self.mgr.sync(now=at(2))
            self.assertEqual(self.ledger.get(KEY).status, "ACKED")
            self.assertEqual(self.ledger.get(KEY).broker_order_id,
                             self.venue.order_by_client(KEY).broker_order_id)
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            self.assertEqual(self.book.snapshot().cash, D("100000"))
            self.assertEqual(len(self.ledger.fills(KEY)), 0)
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.advance({"SPY": D("49")}, at=at(3))
            advance.assert_not_called()
            dispatch.assert_not_called()
        self.assertTrue(self.book.reconciliation_guarded())

        # Fixture only: model a receipt already incurred independently of
        # the recovering manager. This is not a production recovery authority
        # or permission to invoke the local venue under quarantine.
        receipts = self.venue.advance({"SPY": D("49")}, at=at(4))
        self.assertEqual(len(receipts), 1)
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.reopen()
        with patch.object(self.venue, "dispatch") as dispatch, \
                patch.object(self.venue, "advance") as advance, \
                patch.object(self.venue, "expire_session") as expiry:
            self.mgr.sync(now=at(5))
            self.assertEqual(self.ledger.get(KEY).status, "FILLED")
            self.assertEqual(self.book.snapshot().cash, D("95100"))
            self.assertEqual(self.book.snapshot().reserved_cash, D(0))
            self.assertEqual(len(self.ledger.fills(KEY)), 1)
            before = (self.book.snapshot(), self.ledger.fills(KEY))
            self.mgr.sync(now=at(6))
            self.reopen()
            self.mgr.sync(now=at(7))
            self.assertEqual((self.book.snapshot(), self.ledger.fills(KEY)),
                             before)
            dispatch.assert_not_called()
            advance.assert_not_called()
            expiry.assert_not_called()
        self.assertTrue(self.book.reconciliation_guarded())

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

    def test_negative_ack_lookup_failure_retains_sent_hold_across_reopen(self):
        from unittest.mock import patch

        cert = self.recon()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        read_error = OSError("injected refusal evidence read failure")
        with patch.object(self.venue, "dispatch", return_value=bad), \
                patch.object(self.venue, "order_by_client", side_effect=read_error):
            with self.assertRaisesRegex(RuntimeError, "VENUE_INSPECTION_FAILED") as caught:
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        self.assertIs(caught.exception.__cause__, read_error)
        self.reopen()
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("SENT", None, 0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertTrue(self.book.reconciliation_guarded())

    def test_negative_ack_lookup_and_guard_failure_preserve_both_causes(self):
        from unittest.mock import patch
        import sqlite3

        cert = self.recon()
        bad = DispatchAck(KEY, None, False, "INSUFFICIENT_CASH")
        read_error = OSError("injected refusal evidence read failure")
        guard_error = sqlite3.OperationalError("injected quarantine write failure")
        with patch.object(self.venue, "dispatch", return_value=bad), \
                patch.object(self.venue, "order_by_client", side_effect=read_error), \
                patch.object(self.book, "finish_reconciliation", side_effect=guard_error):
            with self.assertRaises(VenueInspectionGuardPersistenceError) as caught:
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        self.assertIs(caught.exception.read_error, read_error)
        self.assertIs(caught.exception.persistence_error, guard_error)
        self.assertIs(caught.exception.__cause__, guard_error)
        self.reopen()
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("SENT", None, 0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.fills(KEY), ())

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
        settled = self.book.snapshot()
        with self.assertRaisesRegex(ValueError, "^DISPATCH_STATE_CHANGED$"):
            self.mgr._send(created, now=at(2))
        self.assertEqual(self.venue.open_orders(), ())
        self.assertEqual(self.ledger.get(KEY), rejected)
        self.assertEqual(self.book.snapshot(), settled)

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

    def _exercise_dispatch_fence(self, *, side, guard, guard_wins):
        """Exercise both lock winners using independent SQLite handles."""
        import sqlite3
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
        other._db.execute("PRAGMA busy_timeout=0")
        from contextlib import contextmanager

        original = self.book.local_dispatch_fence
        dispatch = self.venue.dispatch
        committed = []

        def commit_guard():
            if guard == "CHECKING":
                self.assertIsNotNone(other.begin_reconciliation())
            else:
                self.assertTrue(other.finish_reconciliation(None, fatal=True))
            self.assertTrue(other.reconciliation_guarded())
            committed.append(guard)

        @contextmanager
        def interleave(**kwargs):
            if guard_wins:
                self.assertEqual(self.ledger.get(key).status, "CREATED")
                self.assertFalse(committed)
                commit_guard()
            with original(**kwargs):
                yield

        def observe_dispatch(request, *, client_order_id):
            self.assertFalse(guard_wins)
            # The competing writer cannot commit while dispatch owns the
            # book lock. A zero-timeout attempt avoids a timing-based test.
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                commit_guard()
            self.assertEqual(committed, [])
            self.assertFalse(other.reconciliation_guarded())
            self.assertEqual(request.side, side)
            self.assertEqual(client_order_id, key)
            return dispatch(request, client_order_id=client_order_id)

        try:
            with patch.object(self.book, "local_dispatch_fence",
                              side_effect=interleave), patch.object(
                    self.venue, "dispatch", side_effect=observe_dispatch) as send:
                def execute():
                    if side == "BUY":
                        return self.mgr.execute_entry(
                            self.entry(), self.account(), recon=clean, now=now,
                            reconciled=True)
                    return self.mgr.execute_exit(
                        plan, symbol="SPY", limit_price=D("48"),
                        recon=clean, now=now)

                if guard_wins:
                    with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                        execute()
                    send.assert_not_called()
                    self.assertIsNone(self.venue.order_by_client(key))
                    expected = "CREATED"
                else:
                    result = execute()
                    send.assert_called_once()
                    self.assertEqual(result.status, "ACKED")
                    self.assertIsNotNone(self.venue.order_by_client(key))
                    commit_guard()
                    expected = "ACKED"
            self.assertEqual(committed, [guard])
            self.reopen()
            self.assertTrue(self.book.reconciliation_guarded())
            self.assertEqual(self.ledger.get(key).status, expected)
            if side == "BUY":
                self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            else:
                self.assertEqual(self.book.snapshot().positions,
                                 (("SPY", 100, D("4900")),))
        finally:
            other.close()

    def test_dispatch_fence_buy_checking_guard_wins(self):
        self._exercise_dispatch_fence(side="BUY", guard="CHECKING", guard_wins=True)

    def test_dispatch_fence_buy_checking_dispatch_wins(self):
        self._exercise_dispatch_fence(side="BUY", guard="CHECKING", guard_wins=False)

    def test_dispatch_fence_buy_fatal_guard_wins(self):
        self._exercise_dispatch_fence(side="BUY", guard="FATAL", guard_wins=True)

    def test_dispatch_fence_buy_fatal_dispatch_wins(self):
        self._exercise_dispatch_fence(side="BUY", guard="FATAL", guard_wins=False)

    def test_dispatch_fence_sell_checking_guard_wins(self):
        self._exercise_dispatch_fence(side="SELL", guard="CHECKING", guard_wins=True)

    def test_dispatch_fence_sell_checking_dispatch_wins(self):
        self._exercise_dispatch_fence(side="SELL", guard="CHECKING", guard_wins=False)

    def test_dispatch_fence_sell_fatal_guard_wins(self):
        self._exercise_dispatch_fence(side="SELL", guard="FATAL", guard_wins=True)

    def test_dispatch_fence_sell_fatal_dispatch_wins(self):
        self._exercise_dispatch_fence(side="SELL", guard="FATAL", guard_wins=False)

    def test_bulk_venue_fence_denies_direct_calls_under_quarantine(self):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        token = self.book._begin_loss_observation()
        self.assertIsNotNone(token)
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance, \
                patch.object(self.venue, "expire_session",
                             wraps=self.venue.expire_session) as expiry:
            for owner in (None, token, "a" * 32):
                with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                    self.mgr.advance({"SPY": D("49")}, at=at(1),
                                     _reconciliation_token=owner)
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.expire_session(at=at(100))
            self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                              self.venue.open_orders(),
                              self.venue.account_snapshot()), before)
            self.book.finish_reconciliation(None, fatal=True)
            self.reopen()
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.advance({"SPY": D("49")}, at=at(2))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.expire_session(at=at(100))
            advance.assert_not_called()
            expiry.assert_not_called()
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(KEY).status, "ACKED")

    def _exercise_direct_bulk_namespace_quarantine(self, operation):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        clean = self.recon(at(1))
        self.assertEqual(clean.status, "CLEAN")
        self.book._db.execute(
            "CREATE TRIGGER unsupported_book_trigger AFTER UPDATE ON book_meta "
            "BEGIN SELECT 1; END")
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance, \
                patch.object(self.venue, "expire_session",
                             wraps=self.venue.expire_session) as expiry:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                if operation == "advance":
                    self.mgr.advance({"SPY": D("49")}, at=at(1))
                else:
                    self.mgr.expire_session(at=at(100))
            self.assertEqual(self.book._guard_state(), ("FATAL", None))
            # The offending schema disappears, but the verified local guard
            # must survive a cold reopen and reject different fresh requests.
            self.book._db.execute("DROP TRIGGER unsupported_book_trigger")
            self.reopen()
            self.assertEqual(self.book._guard_state(), ("FATAL", None))
            self.assertIsNone(self.book.begin_reconciliation())
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.advance({"SPY": D("49")}, at=at(2))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.expire_session(at=at(101))
            key = "e" * 64
            with patch.object(self.venue, "dispatch") as dispatch:
                with self.assertRaisesRegex(ValueError, "^PAPER_BOOK_HALTED$"):
                    self.mgr.execute_entry(self.entry(key=key), self.account(),
                                           recon=clean, now=at(2), reconciled=True)
                dispatch.assert_not_called()
            self.assertIsNone(self.ledger.get(key))
            advance.assert_not_called()
            expiry.assert_not_called()
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.account_snapshot()),
                         (replace(before[0], halted=True), *before[1:]))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))

    def test_bulk_venue_fence_rejects_unverified_namespace_before_effects(self):
        self._exercise_direct_bulk_namespace_quarantine("advance")

    def test_bulk_expiry_namespace_refusal_persists_local_fatal(self):
        self._exercise_direct_bulk_namespace_quarantine("expire")

    def test_bulk_venue_fence_preserves_startup_guard_on_namespace_refusal(self):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        self.book._db.execute(
            "CREATE TRIGGER unsupported_book_trigger AFTER UPDATE ON book_meta "
            "BEGIN SELECT 1; END")
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                self.mgr.advance({"SPY": D("49")}, at=at(2),
                                 _reconciliation_token=token)
            advance.assert_not_called()
        self.reopen()
        self.assertEqual(self.book._guard_state(), ("CHECKING", token))
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.account_snapshot()),
                         before)

    def test_bulk_venue_fence_never_writes_through_unverified_guard_trigger(self):
        from unittest.mock import patch
        self.book._db.execute(
            "CREATE TRIGGER unsupported_guard_trigger AFTER UPDATE ON reconciliation_guard "
            "BEGIN SELECT 1; END")
        before = self.book._db.total_changes
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED") as refused:
                self.mgr.advance({}, at=at(1))
            advance.assert_not_called()
        self.assertIn("Local FATAL containment not verified", refused.exception.__notes__)
        self.assertEqual(self.book._db.total_changes, before)
        self.assertEqual(self.book._guard_state(), ("CLEAR", None))

    def test_warm_legacy_schema_drift_denies_bulk_effects(self):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        # A compatible-looking schema can change after the versioned book
        # has been validated. A trigger-only check would accept this DDL.
        self.book._db.execute("ALTER TABLE book_meta ADD COLUMN extra TEXT")
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance, \
                patch.object(self.venue, "expire_session",
                             wraps=self.venue.expire_session) as expiry:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
            self.assertEqual(self.book._guard_state(), ("FATAL", None))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.expire_session(at=at(100))
            advance.assert_not_called()
            expiry.assert_not_called()
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.account_snapshot()),
                         (replace(before[0], halted=True), *before[1:]))

    def _exercise_direct_admission_schema_quarantine(self, operation):
        import subprocess
        import sys
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        clean = self.recon(at(1))
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.account_snapshot())
        # A separate process detects drift through only the direct admission
        # fence. Restore the original DDL, then terminate without cleanup.
        # No bulk operation is allowed to create the FATAL evidence.
        code = """
import os
import sys
from pathlib import Path
from alphora.reservations import OfflineReservations

book = OfflineReservations(Path(sys.argv[1]), session_id="2026-11-02")
original = book._db.execute(
    "SELECT sql FROM main.sqlite_master WHERE name='book_meta'").fetchone()
book._db.execute("ALTER TABLE book_meta ADD COLUMN extra TEXT")
fence = (book.local_dispatch_fence if sys.argv[2] == "buy"
         else book.local_new_sell_intent_fence)
try:
    with fence():
        raise AssertionError("Unexpected admission")
except ValueError as exc:
    assert str(exc) == "LEGACY_DISPATCH_SCHEMA_UNVERIFIED", str(exc)
else:
    raise AssertionError("Missing refusal")
assert book._guard_state() == ("FATAL", None)
book._db.execute("ALTER TABLE book_meta DROP COLUMN extra")
assert book._db.execute(
    "SELECT sql FROM main.sqlite_master WHERE name='book_meta'").fetchone() == original
os._exit(73)
"""
        result = subprocess.run(
            [sys.executable, "-c", code,
             str(Path(self.tmp.name) / "book.sqlite"), operation],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        self.reopen()
        self.assertEqual(self.book._guard_state(), ("FATAL", None))
        self.assertIsNone(self.book.begin_reconciliation())
        for fence in (self.book.local_dispatch_fence,
                      self.book.local_new_sell_intent_fence):
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                with fence():
                    self.fail("Unexpected financial admission")
        key = "e" * 64
        with patch.object(self.venue, "dispatch") as dispatch, \
                patch.object(self.venue, "advance") as advance, \
                patch.object(self.venue, "expire_session") as expiry:
            with self.assertRaisesRegex(ValueError, "^PAPER_BOOK_HALTED$"):
                self.mgr.execute_entry(self.entry(key=key), self.account(),
                                       recon=clean, now=at(2), reconciled=True)
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.advance({"SPY": D("49")}, at=at(2))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.mgr.expire_session(at=at(100))
            dispatch.assert_not_called()
            advance.assert_not_called()
            expiry.assert_not_called()
        self.assertIsNone(self.ledger.get(key))
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.account_snapshot()),
                         (replace(before[0], halted=True), *before[1:]))

    def test_direct_buy_fence_schema_refusal_survives_abrupt_reopen(self):
        self._exercise_direct_admission_schema_quarantine("buy")

    def test_direct_sell_fence_schema_refusal_survives_abrupt_reopen(self):
        self._exercise_direct_admission_schema_quarantine("sell")

    def test_direct_admission_never_writes_unverified_guard(self):
        self.book._db.execute(
            "CREATE TRIGGER unsupported_guard_trigger AFTER UPDATE ON reconciliation_guard "
            "BEGIN SELECT 1; END")
        before = self.book._db.total_changes
        for fence in (self.book.local_dispatch_fence,
                      self.book.local_new_sell_intent_fence):
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED") as refused:
                with fence():
                    self.fail("Unexpected financial admission")
            self.assertIn("Local FATAL containment not verified", refused.exception.__notes__)
            self.assertEqual(self.book._db.total_changes, before)
            self.assertEqual(self.book._guard_state(), ("CLEAR", None))

    def test_warm_guard_schema_drift_never_writes_unverified_guard(self):
        from unittest.mock import patch
        self.book._db.execute(
            "ALTER TABLE reconciliation_guard ADD COLUMN extra TEXT")
        before = self.book._db.total_changes
        with patch.object(self.venue, "expire_session",
                          wraps=self.venue.expire_session) as expiry:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED") as refused:
                self.mgr.expire_session(at=at(100))
            expiry.assert_not_called()
        self.assertIn("Local FATAL containment not verified", refused.exception.__notes__)
        self.assertEqual(self.book._db.total_changes, before)
        self.assertEqual(self.book._guard_state(), ("CLEAR", None))

    def test_bulk_venue_fence_requires_exact_startup_owner(self):
        from unittest.mock import patch
        token = self.book.begin_reconciliation()
        with patch.object(self.venue, "advance", wraps=self.venue.advance) as advance:
            for wrong in (None, "a" * 32):
                with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                    self.mgr.advance({}, at=at(1), _reconciliation_token=wrong)
            advance.assert_not_called()
            self.mgr.advance({}, at=at(1), _reconciliation_token=token)
            advance.assert_called_once()
        self.assertTrue(self.book.reconciliation_guarded())
        self.book.finish_reconciliation(token, fatal=False)
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
            self.mgr.advance({}, at=at(2), _reconciliation_token=token)

    def test_bulk_venue_fence_serializes_competing_guard_writer(self):
        import sqlite3
        from unittest.mock import patch
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        other._db.execute("PRAGMA busy_timeout=0")
        try:
            self.mgr.execute_entry(self.entry(), self.account(),
                                   recon=self.recon(), now=at(), reconciled=True)
            for name in ("advance", "expire_session"):
                with self.subTest(operation=name):
                    original = getattr(self.venue, name)

                    def mutate(*args, **kwargs):
                        with self.assertRaises(sqlite3.OperationalError) as locked:
                            other.finish_reconciliation(None, fatal=True)
                        self.assertEqual(locked.exception.sqlite_errorcode,
                                         sqlite3.SQLITE_BUSY)
                        self.assertFalse(other.reconciliation_guarded())
                        return original(*args, **kwargs)

                    with patch.object(self.venue, name, side_effect=mutate) as call:
                        if name == "advance":
                            self.mgr.advance({"SPY": D("51")}, at=at(1))
                        else:
                            self.mgr.expire_session(at=at(100))
                        call.assert_called_once()
            self.assertEqual(self.book.snapshot().reserved_cash, D(0))
            self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
            other.finish_reconciliation(None, fatal=True)
            self.assertTrue(self.book.reconciliation_guarded())
        finally:
            other.close()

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

    def test_sync_rejects_wrong_venue_order_before_recording_receipt(self):
        from unittest.mock import patch

        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        self.venue.advance({"SPY": D("49")}, at=at(1))
        original = self.venue.order_status(view.broker_order_id)
        before = self.book.snapshot()
        with patch.object(self.venue, "order_status",
                          return_value=replace(original, symbol="QQQ")):
            with self.assertRaisesRegex(RuntimeError, "SYNC_RECEIPT_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.ledger.get(KEY), view)
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.fills(KEY), ())

    def test_sync_preflights_complete_batch_before_any_receipt_posting(self):
        from unittest.mock import patch

        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        # Synthetic split batch: a valid first component and a wrong-client
        # second component; quantities still total the asserted full fill.
        first = replace(receipt, fill_id="split-1", qty=40)
        second = replace(receipt, fill_id="split-2", qty=60)
        before = self.book.snapshot()
        for bad in (replace(second, client_order_id="wrong-client"),
                    replace(second, fill_id="invalid id"),
                    replace(second, fill_id=first.fill_id)):
            with self.subTest(receipt=bad):
                with patch.object(self.venue, "fills", return_value=(first, bad)):
                    with self.assertRaisesRegex(RuntimeError,
                                                "SYNC_RECEIPT_DIVERGENCE"):
                        self.mgr.sync(now=at(2))
                self.assertEqual(self.ledger.get(KEY), view)
                self.assertEqual(self.ledger.fills(KEY), ())
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.ledger.fills(KEY), ())

    def test_sync_rejects_incoherent_status_before_posting_any_fill(self):
        from unittest.mock import patch

        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        receipt, = self.venue.advance({"SPY": D("49")}, at=at(1))
        original = self.venue.order_status(view.broker_order_id)
        before = self.book.snapshot()
        partial = replace(receipt, qty=40)
        for status, quantity, receipts in (
                ("REJECTED", 40, (partial,)),
                ("ACCEPTED", 40, (partial,)),
                ("PARTIALLY_FILLED", 0, ())):
            with self.subTest(status=status):
                asserted = replace(original, status=status, filled=quantity)
                with patch.object(self.venue, "order_status", return_value=asserted):
                    with patch.object(self.venue, "fills", return_value=receipts):
                        with self.assertRaisesRegex(RuntimeError,
                                                    "SYNC_RECEIPT_DIVERGENCE"):
                            self.mgr.sync(now=at(2))
                self.assertEqual(self.ledger.get(KEY), view)
                self.assertEqual(self.ledger.fills(KEY), ())
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.ledger.fills(KEY), ())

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
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_direct_sync_missing_acked_order_latches_fatal_on_reopen(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        # An ACKED reducing intent with a genuine prior filled position.
        # Do not bypass the held-instrument mark receipt gate for a new BUY.
        exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("10"),
                             "b" * 64, "SPY")
        view = self.mgr.execute_exit(exit_plan, symbol="SPY",
                                     limit_price=D("50"),
                                     recon=self.recon(at(2)), now=at(2))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        receipts = self.ledger.fills(KEY)
        self.assertTrue(before.positions)
        self.assertTrue(receipts)
        self.assertEqual(view.status, "ACKED")
        with patch.object(self.venue, "order_status", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ORDER_MISSING"):
                self.mgr.sync(now=at(3))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        # Even a subsequent successful sync cannot clear the permanent veto.
        self.mgr.sync(now=at(4))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)

    def test_direct_sync_missing_terminal_buy_order_preserves_accepted_fill(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        receipts = self.ledger.fills(KEY)
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        self.assertTrue(receipts)
        self.assertTrue(before.pending)
        self.reopen()
        with patch.object(self.venue, "order_status", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "TERMINAL_BUY_ORDER_DIVERGENCE"):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        for now in (at(3), at(4)):
            self.mgr.sync(now=now)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D("4900")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)

    def test_sync_adapter_read_failure_preserves_acked_buy_and_replays(self):
        from unittest.mock import patch

        view = self.mgr.execute_entry(self.entry(), self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)
        self.assertEqual(view.status, "ACKED")
        self.venue.advance({"SPY": D("49")}, at=at(1))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        for method in ("order_status", "fills"):
            with self.subTest(method=method):
                with patch.object(self.venue, method,
                                  side_effect=OSError("injected local read failure")):
                    with self.assertRaisesRegex(RuntimeError, "VENUE_INSPECTION_FAILED") as raised:
                        self.mgr.sync(now=at(2))
                self.assertIsInstance(raised.exception.__cause__, OSError)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.ledger.orders(), orders)
                self.assertEqual(self.ledger.fills(KEY), ())
                self.reopen()
                self.assertTrue(self.book.reconciliation_guarded())
        for now in (at(3), at(4)):
            self.mgr.sync(now=now)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D("4900")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertTrue(self.book.reconciliation_guarded())

    def test_sync_read_and_guard_write_failures_preserve_both_causes(self):
        import sqlite3
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.venue.advance({"SPY": D("49")}, at=at(1))
        # Establish CHECKING explicitly. Production owner-bound admission
        # before all venue reads is a separate integration requirement.
        self.assertIsNotNone(self.book.begin_reconciliation())
        before = self.book.snapshot()
        orders = self.ledger.orders()
        read_error = OSError("injected local read failure")
        self.book._db.execute("PRAGMA busy_timeout=20")
        writer = sqlite3.connect(str(Path(self.tmp.name) / "book.sqlite"),
                                 isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with patch.object(self.venue, "order_status",
                              side_effect=read_error):
                with self.assertRaisesRegex(
                        VenueInspectionGuardPersistenceError,
                        "VENUE_INSPECTION_GUARD_PERSISTENCE_FAILED") as raised:
                    self.mgr.sync(now=at(2))
            error = raised.exception
            self.assertIs(error.read_error, read_error)
            self.assertIsInstance(error.persistence_error,
                                  sqlite3.OperationalError)
            self.assertIs(error.__cause__, error.persistence_error)
            self.assertIs(error.persistence_error.__context__, read_error)
        finally:
            if writer.in_transaction:
                writer.rollback()
            writer.close()
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), ())
        # Once storage is available, preserve the veto and account for the
        # incurred fill; this is not a new dispatch or an automatic retry.
        self.book.finish_reconciliation(None, fatal=True)
        for now in (at(3), at(4)):
            self.mgr.sync(now=now)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertTrue(self.book.reconciliation_guarded())

    def test_sync_interruption_is_not_translated_to_venue_verdict(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.assertIsNotNone(self.book.begin_reconciliation())
        before = self.book.snapshot()
        orders = self.ledger.orders()
        with patch.object(self.venue, "order_status",
                          side_effect=KeyboardInterrupt):
            with patch.object(self.book, "finish_reconciliation") as finish:
                with self.assertRaises(KeyboardInterrupt):
                    self.mgr.sync(now=at(1))
                finish.assert_not_called()
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger.orders(), orders)

    def test_sync_adapter_read_failure_does_not_resolve_missing_sent(self):
        from unittest.mock import patch

        self._created_for_local_rejection()
        self.ledger.mark_sent(KEY, now=at(1))
        before = self.book.snapshot()
        order = self.ledger.get(KEY)
        with patch.object(self.venue, "order_by_client",
                          side_effect=OSError("injected local read failure")):
            with self.assertRaisesRegex(RuntimeError, "VENUE_INSPECTION_FAILED"):
                self.mgr.sync(now=at(2))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.get(KEY), order)
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.mgr.sync(now=at(3)),
                         (f"UNRESOLVED_DISPATCH:{KEY}",))
        self.assertEqual(self.ledger.get(KEY), order)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_terminal_recovery_adapter_read_failure_preserves_accepted_fill(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        receipts = self.ledger.fills(KEY)
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        for method in ("order_status", "fills"):
            with self.subTest(method=method):
                with patch.object(self.venue, method,
                                  side_effect=OSError("injected local read failure")):
                    with self.assertRaisesRegex(RuntimeError, "VENUE_INSPECTION_FAILED"):
                        self.mgr.sync(now=at(2))
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.ledger.orders(), orders)
                self.assertEqual(self.ledger.fills(KEY), receipts)
                self.reopen()
                self.assertTrue(self.book.reconciliation_guarded())
        for now in (at(3), at(4)):
            self.mgr.sync(now=now)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D("4900")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)
        self.assertTrue(self.book.reconciliation_guarded())

    def test_local_rejection_adapter_read_failure_keeps_hold_until_proof(self):
        from unittest.mock import patch

        created = self._created_for_local_rejection()
        before = self.book.snapshot()
        with patch.object(self.venue, "order_by_client",
                          side_effect=OSError("injected local read failure")):
            with self.assertRaisesRegex(RuntimeError, "VENUE_INSPECTION_FAILED"):
                self.mgr._settle_local_reject(created, "RISK_VETO", at(1))
        rejected = self.ledger.get(KEY)
        self.assertEqual(rejected.status, "REJECTED")
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.get(KEY), rejected)
        for now in (at(2), at(3)):
            self.mgr.sync(now=now)
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.ledger.get(KEY), rejected)
        self.assertTrue(self.book.reconciliation_guarded())

    def _assert_malformed_terminal_recovery(self, mutate, *, order=False):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(qty="1"), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(OfflineReservations, "record_hypothetical_fill",
                          side_effect=RuntimeError("INJECTED_BOOK_WRITE_FAILURE")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_BOOK_WRITE_FAILURE"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        view = self.ledger.get(KEY)
        self.assertEqual(view.status, "FILLED")
        before = self.book.snapshot()
        orders = self.ledger.orders()
        receipts = self.ledger.fills(KEY)
        self.assertTrue(before.pending)
        self.assertFalse(before.halted)
        self.assertFalse(self.book.reconciliation_guarded())
        asserted = (self.venue.order_status(view.broker_order_id) if order
                    else self.venue.fills(view.broker_order_id))
        self.reopen()
        method = "order_status" if order else "fills"
        error = ("TERMINAL_BUY_ORDER_DIVERGENCE" if order
                 else "TERMINAL_BUY_FILL_DIVERGENCE")
        with patch.object(self.venue, method, return_value=mutate(asserted)):
            with self.assertRaisesRegex(RuntimeError, error):
                self.mgr.sync(now=at(2))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertTrue(self.book.snapshot().halted)
        for now in (at(3), at(4)):
            self.mgr.sync(now=now)
        self.assertEqual(self.book.snapshot().cash, D("99951"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 1, D("49")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.ledger.fills(KEY), receipts)

    def test_terminal_recovery_rejects_null_receipt_container(self):
        self._assert_malformed_terminal_recovery(lambda _: None)

    def test_terminal_recovery_rejects_list_receipt_container(self):
        self._assert_malformed_terminal_recovery(list)

    def test_terminal_recovery_rejects_null_receipt_member(self):
        self._assert_malformed_terminal_recovery(lambda _: (None,))

    def test_terminal_recovery_rejects_unhashable_receipt_id(self):
        self._assert_malformed_terminal_recovery(
            lambda rs: (replace(rs[0], fill_id=[]),))

    def test_terminal_recovery_rejects_boolean_receipt_quantity(self):
        self._assert_malformed_terminal_recovery(
            lambda rs: (replace(rs[0], qty=True),))

    def test_terminal_recovery_rejects_float_receipt_price(self):
        self._assert_malformed_terminal_recovery(
            lambda rs: (replace(rs[0], price=float(rs[0].price)),))

    def test_terminal_recovery_rejects_utc_underflow(self):
        self._assert_malformed_terminal_recovery(
            lambda rs: (replace(rs[0], occurred_at=datetime.min.replace(
                tzinfo=timezone(timedelta(hours=1)))),))

    def test_terminal_recovery_rejects_boolean_order_quantity(self):
        self._assert_malformed_terminal_recovery(
            lambda order: replace(order, qty=True), order=True)

    def test_terminal_recovery_rejects_untyped_order(self):
        self._assert_malformed_terminal_recovery(lambda _: object(), order=True)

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

    def _exercise_existing_guard_before_new_sell(self, *, fatal):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        clean = self.recon(at(2))
        self.assertEqual(clean.status, "CLEAN")
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        try:
            if fatal:
                self.assertTrue(other.finish_reconciliation(None, fatal=True))
            else:
                self.assertIsNotNone(other.begin_reconciliation())
        finally:
            other.close()
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.open_orders(), self.venue.positions())
        key = "e" * 64
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT",
                        D("40"), key, "SPY")
        with patch.object(self.venue, "dispatch") as send:
            with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("48"),
                                      recon=clean, now=at(2))
            send.assert_not_called()
        self.assertIsNone(self.ledger.get(key))
        self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                          self.venue.open_orders(), self.venue.positions()), before)

    def test_existing_checking_guard_blocks_new_sell_before_ledger_creation(self):
        self._exercise_existing_guard_before_new_sell(fatal=False)

    def test_existing_fatal_guard_blocks_new_sell_before_ledger_creation(self):
        self._exercise_existing_guard_before_new_sell(fatal=True)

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

    def test_legacy_exit_fee_deficit_contained_before_any_intent(self):
        self.venue = PaperBrokerAdapter(fee_per_order=D("10"))
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)
        self.mgr.execute_entry(self.entry(), self.account(), fee_budget=D("10"),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.book.halt()
        before = (self.book.snapshot(), self.ledger.orders(),
                  self.venue.account_snapshot(), self.venue.positions())
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("1"),
                        "b" * 64, "SPY")
        for limit in (D("0.01"), D("9.98"), D("9.99")):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(
                        ValueError, "SELL_FEE_HOLD_REQUIRES_DURABLE_OWNER"):
                    self.mgr.execute_exit(plan, symbol="SPY", limit_price=limit,
                                          fee_budget=D("10"),
                                          recon=self.recon(at(2)), now=at(2))
                self.assertEqual((self.book.snapshot(), self.ledger.orders(),
                                  self.venue.account_snapshot(),
                                  self.venue.positions()), before)
                self.assertIsNone(self.venue.order_by_client(plan.intent_key))
        # Zero net proceeds is representable by the legacy book. A loss
        # halt must not prevent this supported reducing exit.
        view = self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("10"),
                                     fee_budget=D("10"),
                                     recon=self.recon(at(2)), now=at(2))
        self.assertEqual(view.status, "ACKED")
        self.mgr.advance({"SPY": D("10")}, at=at(3))
        self.assertEqual(self.ledger.get(plan.intent_key).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, before[0].cash)
        self.assertEqual(self.venue.account_snapshot().cash, before[0].cash)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.mgr.sync(now=at(4)), ())
        self.reopen()
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.book.snapshot().cash, before[0].cash)

    def test_legacy_created_fee_deficit_never_claims_sent_slot(self):
        self.venue = PaperBrokerAdapter(fee_per_order=D("10"))
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)
        key = "b" * 64
        created = self.ledger.create(key, symbol="SPY", side="SELL", qty=1,
                                     limit_price=D("9.99"), stop_price=None,
                                     now=at())
        before = self.book.snapshot()
        with self.assertRaisesRegex(
                ValueError, "SELL_FEE_HOLD_REQUIRES_DURABLE_OWNER"):
            self.mgr._send(created, now=at(1))
        self.assertEqual(self.ledger.get(key), created)
        self.assertEqual(self.book.snapshot(), before)
        self.assertIsNone(self.venue.order_by_client(key))

    def test_blocked_created_sell_reopen_cancel_then_reducing_exit(self):
        # Reopen the persistent book and ledger, retaining the same offline
        # venue. This is not a cold venue restart or an incurred-fill recovery.
        self.venue = PaperBrokerAdapter(fee_per_order=D("10"))
        self.mgr = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=self.venue)
        self.mgr.execute_entry(self.entry(), self.account(), fee_budget=D("10"),
                               recon=self.recon(), now=at(), reconciled=True)
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.book.halt()
        key = "b" * 64
        created = self.ledger.create(key, symbol="SPY", side="SELL", qty=1,
                                     limit_price=D("9.99"), stop_price=None,
                                     now=at(2))
        before = (self.book.snapshot(), self.venue.account_snapshot(),
                  self.venue.positions())
        self.reopen()
        self.assertEqual(self.ledger.get(key), created)
        self.assertTrue(self.book.snapshot().halted)
        self.assertIsNone(self.venue.order_by_client(key))
        warned = self.recon(at(2))
        self.assertEqual(warned.status, "WARN")
        self.assertIn(("UNDELIVERED_INTENT", key),
                      {(d.kind, d.detail) for d in warned.diffs})
        with self.assertRaisesRegex(
                ValueError, "SELL_FEE_HOLD_REQUIRES_DURABLE_OWNER"):
            self.mgr._send(created, now=at(2))
        self.assertEqual(self.mgr.sync(now=at(2)), ())
        self.assertEqual(self.ledger.get(key), created)
        plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("1"),
                        "c" * 64, "SPY")
        with self.assertRaisesRegex(
                ValueError, "STALE_OR_UNCLEAN_RECONCILIATION"):
            self.mgr.execute_exit(plan, symbol="SPY", limit_price=D("10"),
                                  fee_budget=D("10"), recon=warned, now=at(2))
        self.assertIsNone(self.ledger.get(plan.intent_key))
        cancelled = self.mgr.cancel(key, now=at(3))
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(cancelled.filled, 0)
        self.assertIsNone(cancelled.broker_order_id)
        self.assertEqual(self.mgr.cancel(key, now=at(3)), cancelled)
        self.assertEqual(self.ledger.fills(key), ())
        self.assertIsNone(self.venue.order_by_client(key))
        self.assertEqual((self.book.snapshot(), self.venue.account_snapshot(),
                          self.venue.positions()), before)
        self.reopen()
        self.assertEqual(self.ledger.get(key), cancelled)
        clean = self.recon(at(4))
        self.assertEqual(clean.status, "CLEAN")
        exit_view = self.mgr.execute_exit(
            plan, symbol="SPY", limit_price=D("10"), fee_budget=D("10"),
            recon=clean, now=at(4))
        self.assertEqual(exit_view.status, "ACKED")
        events = self.mgr.advance({"SPY": D("10")}, at=at(5))
        self.assertEqual(len(events), 1)
        self.assertEqual(self.ledger.get(plan.intent_key).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(plan.intent_key)), 1)
        self.assertEqual(self.book.snapshot().cash, before[0].cash)
        self.assertEqual(self.venue.account_snapshot().cash, before[0].cash)
        self.assertEqual(self.book.snapshot().positions[0][1], 99)
        self.assertEqual(self.venue.positions()[0].qty, 99)
        self.assertTrue(self.book.snapshot().halted)
        self.reopen()
        self.assertEqual(self.mgr.sync(now=at(6)), ())
        self.assertEqual(len(self.ledger.fills(plan.intent_key)), 1)
        self.assertEqual(self.ledger.get(key), cancelled)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.recon(at(6)).status, "CLEAN")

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

    def test_unsent_cancel_interrupted_release_recovers_without_dispatch(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("local release interrupted")):
            with self.assertRaisesRegex(OSError, "local release interrupted"):
                self.mgr.cancel(KEY, now=at(1))
        cancelled = self.ledger.get(KEY)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY), cancelled)
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY),
                         self.ledger.get(KEY))
        with patch.object(self.venue, "dispatch",
                          side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(2))
            settled = self.book.snapshot()
            self.assertEqual(self.ledger.get(KEY), cancelled)
            self.reopen()
            self.mgr.sync(now=at(3))
        self.reopen()
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().positions, ())
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.ledger.get(KEY), cancelled)
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY), cancelled)
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertIsNone(self.venue.order_by_client(KEY))
        self.assertEqual(self.recon(at(3)).status, "CLEAN")

    def test_unsent_cancel_direct_retry_preserves_guard_and_releases_once(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("local release interrupted")):
            with self.assertRaisesRegex(OSError, "local release interrupted"):
                self.mgr.cancel(KEY, now=at(1))
        cancelled = self.ledger.get(KEY)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY), cancelled)
        self.book.finish_reconciliation(None, fatal=True)
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.assertEqual(self.mgr.cancel(KEY, now=at(2)), cancelled)
            settled = self.book.snapshot()
            self.reopen()
            self.assertEqual(self.mgr.cancel(KEY, now=at(3)), cancelled)
        self.reopen()
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().positions, ())
        self.assertEqual(self.ledger.local_cancellation_receipt(KEY), cancelled)
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertIsNone(self.venue.order_by_client(KEY))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_local_cancel_receipt_read_failure_latches_guard_after_accepted_fill(self):
        from unittest.mock import patch
        other = "d" * 64
        self.mgr.execute_entry(self.entry(other, symbol="QQQ"),
                               self.account(), recon=self.recon(),
                               now=at(), reconciled=True)
        self._created_for_local_rejection()
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        self.venue.advance({"QQQ": D("49")}, at=at(2))
        read_error = OSError("local receipt read interrupted")
        with patch.object(self.ledger, "local_cancellation_receipt",
                          side_effect=read_error):
            with self.assertRaisesRegex(
                    RuntimeError, "^LOCAL_CANCEL_RECEIPT_INSPECTION_FAILED$") as raised:
                self.mgr.sync(now=at(3))
        self.assertIs(raised.exception.__cause__, read_error)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.ledger.get(other).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(other)), 1)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(4))
            self.mgr.sync(now=at(5))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(len(self.ledger.fills(other)), 1)

    def test_direct_local_cancel_receipt_read_failure_retains_hold(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        read_error = OSError("local receipt unreadable")
        with patch.object(self.ledger, "local_cancellation_receipt",
                          side_effect=read_error):
            with self.assertRaisesRegex(
                    RuntimeError, "^LOCAL_CANCEL_RECEIPT_INSPECTION_FAILED$") as raised:
                self.mgr.cancel(KEY, now=at(1))
        self.assertIs(raised.exception.__cause__, read_error)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertIsNone(self.venue.order_by_client(KEY))
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.cancel(KEY, now=at(2))
            self.mgr.cancel(KEY, now=at(3))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_local_cancel_receipt_and_guard_failure_preserve_both_causes(self):
        from unittest.mock import patch
        self._created_for_local_rejection()
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        # Existing durable CHECKING is a fixture, not proof of pre-read fencing.
        self.assertIsNotNone(self.book.begin_reconciliation())
        read_error = OSError("local receipt unreadable")
        persistence_error = OSError("guard write interrupted")
        with patch.object(self.ledger, "local_cancellation_receipt",
                          side_effect=read_error), patch.object(
                              self.book, "finish_reconciliation",
                              side_effect=persistence_error):
            with self.assertRaisesRegex(
                    LocalCancellationReceiptGuardPersistenceError,
                    "^LOCAL_CANCEL_RECEIPT_GUARD_PERSISTENCE_FAILED$") as raised:
                self.mgr.sync(now=at(2))
        self.assertIs(raised.exception.read_error, read_error)
        self.assertIs(raised.exception.persistence_error, persistence_error)
        self.assertIs(raised.exception.__cause__, persistence_error)
        self.assertIs(persistence_error.__context__, read_error)
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertIsNone(self.venue.order_by_client(KEY))

    def _assert_unsent_cancel_venue_conflict_retains_hold(self, *, direct):
        """A CREATED-only receipt cannot override contradictory venue evidence."""
        from unittest.mock import patch

        self._created_for_local_rejection()
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("local release interrupted")):
            with self.assertRaisesRegex(OSError, "local release interrupted"):
                self.mgr.cancel(KEY, now=at(1))
        receipt = self.ledger.local_cancellation_receipt(KEY)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt, self.ledger.get(KEY))
        self.assertEqual(receipt.status, "CANCELLED")
        self.assertIsNone(receipt.broker_order_id)
        before = self.book.snapshot()
        self.assertEqual(before.reserved_cash, D("5000"))
        self.assertEqual(before.cash, D("100000"))
        self.assertEqual(before.positions, ())
        rows = self.ledger._transaction_rows()
        self.assertEqual(self.ledger.fills(KEY), ())

        # Deliberately contradict the local receipt using only the in-memory
        # paper adapter, never the manager or any external venue.
        self.venue.dispatch(DispatchRequest("SPY", "BUY", 100, D("50")),
                            client_order_id=KEY)
        venue_order = self.venue.order_by_client(KEY)
        self.assertIsNotNone(venue_order)
        venue_account = self.venue.account_snapshot()
        self.reopen()
        for now in (at(2), at(3), at(4)):
            with patch.object(self.venue, "dispatch",
                              side_effect=AssertionError("redispatch")), \
                    patch.object(self.venue, "cancel",
                                 side_effect=AssertionError("unexpected cancel")):
                with self.assertRaisesRegex(RuntimeError, "LOCAL_CANCEL_DIVERGENCE"):
                    if direct:
                        self.mgr.cancel(KEY, now=now)
                    else:
                        self.mgr.sync(now=now)
            self.assertEqual(self.book._guard_state()[0], "FATAL")
            self.assertEqual(self.book.snapshot(), replace(before, halted=True))
            self.assertEqual(self.ledger._transaction_rows(), rows)
            self.assertEqual(self.ledger.local_cancellation_receipt(KEY), receipt)
            self.assertEqual(self.ledger.get(KEY), receipt)
            self.assertEqual(self.ledger.fills(KEY), ())
            self.assertEqual(self.venue.order_by_client(KEY), venue_order)
            self.assertEqual(self.venue.account_snapshot(), venue_account)
            self.reopen()
            self.assertEqual(self.book._guard_state()[0], "FATAL")
            self.assertTrue(self.book.reconciliation_guarded())
            self.assertEqual(self.book.snapshot(), replace(before, halted=True))
            self.assertEqual(self.ledger._transaction_rows(), rows)
            self.assertEqual(self.ledger.local_cancellation_receipt(KEY), receipt)

    def test_unsent_cancel_direct_retry_preserves_hold_on_venue_conflict(self):
        self._assert_unsent_cancel_venue_conflict_retains_hold(direct=True)

    def test_unsent_cancel_sync_preserves_hold_on_venue_conflict(self):
        self._assert_unsent_cancel_venue_conflict_retains_hold(direct=False)

    def _assert_sent_absence_retains_hold(self, *, direct):
        """SENT absence is not a CREATED-only cancellation receipt."""
        from unittest.mock import patch

        self._created_for_local_rejection()
        self.ledger.mark_sent(KEY, now=at(1))
        self.ledger.mark_cancelled(KEY, now=at(2), confirmed_absent=True)
        cancelled = self.ledger.get(KEY)
        self.assertEqual(cancelled.status, "CANCELLED")
        before = self.book.snapshot()
        self.assertEqual(before.reserved_cash, D("5000"))
        self.assertEqual(before.cash, D("100000"))
        self.assertEqual(before.positions, ())
        rows = self.ledger._transaction_rows()
        venue_account = self.venue.account_snapshot()

        # Each test has its own fixture. In particular no sync can mask
        # a defect in the first direct cancellation retry after reopen.
        for now in (at(3), at(4), at(5)):
            self.reopen()
            self.assertIsNone(self.ledger.local_cancellation_receipt(KEY))
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            self.assertEqual(self.ledger.get(KEY), cancelled)
            with patch.object(self.venue, "dispatch",
                              side_effect=AssertionError("redispatch")), \
                    patch.object(self.venue, "cancel",
                                 side_effect=AssertionError("unexpected cancel")):
                if direct:
                    self.assertEqual(self.mgr.cancel(KEY, now=now), cancelled)
                else:
                    self.mgr.sync(now=now)
            self.assertIsNone(self.ledger.local_cancellation_receipt(KEY))
            self.assertEqual(self.book.snapshot(), before)
            self.assertEqual(self.ledger.get(KEY), cancelled)
            self.assertEqual(self.ledger._transaction_rows(), rows)
            self.assertEqual(self.ledger.fills(KEY), ())
            self.assertIsNone(self.venue.order_by_client(KEY))
            self.assertEqual(self.venue.account_snapshot(), venue_account)
        self.reopen()
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger._transaction_rows(), rows)
        self.assertIsNone(self.ledger.local_cancellation_receipt(KEY))

    def test_unsent_cancel_recovery_excludes_sent_absence(self):
        self._assert_sent_absence_retains_hold(direct=False)

    def test_unsent_cancel_direct_retry_excludes_sent_absence(self):
        self._assert_sent_absence_retains_hold(direct=True)

    def test_unsent_cancel_mismatched_hold_preserves_unrelated_fill(self):
        other = "d" * 64
        self.mgr.execute_entry(self.entry(other, symbol="QQQ"),
                               self.account(), recon=self.recon(),
                               now=at(), reconciled=True)
        plan = self.entry()
        self.book.reserve_buy(KEY, self.account(), plan.proposal, reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("47"), now=at())
        self.ledger.request_cancel(KEY, now=at(1), require_created=True)
        self.reopen()
        self.assertEqual(len(self.venue.advance({"QQQ": D("49")}, at=at(2))), 1)
        for now in (at(3), at(4)):
            with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
                self.mgr.sync(now=now)
        self.reopen()
        self.assertEqual(self.ledger.get(other).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(other)), 1)
        self.assertEqual(self.book.snapshot().positions, (("QQQ", 100, D("4900")),))
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.reconciliation_guarded())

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


    def _asserted_venue_rejection(self):
        # Synthetic acknowledged order followed by an asserted venue rejection;
        # PaperBrokerAdapter does not itself generate this terminal transition.
        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        return replace(self.venue.order_by_client(KEY), status="REJECTED")

    def test_venue_terminal_rejection_matching_hold_releases_once(self):
        from unittest.mock import patch

        venue = self._asserted_venue_rejection()
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(1))
            self.reopen()
            self.mgr.sync(now=at(2))
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.terminal_reason),
                         ("REJECTED", "VENUE_REJECTED"))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))

    def test_venue_terminal_rejection_mismatched_hold_retains_cash(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        venue = self._asserted_venue_rejection()
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute("UPDATE buy_intents SET stop_price='47' WHERE id=?", (KEY,))
        self.reopen()
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue):
            for moment in (at(1), at(2)):
                with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=moment)
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "REJECTED")
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_venue_terminal_rejection_missing_client_evidence_preserves_hold(self):
        from unittest.mock import patch

        venue = self._asserted_venue_rejection()
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(1))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "REJECTED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_venue_terminal_rejection_interrupted_release_recovers_without_dispatch(self):
        from unittest.mock import patch

        venue = self._asserted_venue_rejection()
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            with patch.object(self.book, "cancel_remaining", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    self.mgr.sync(now=at(1))
            self.assertEqual(self.ledger.get(KEY).status, "REJECTED")
            self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
            self.reopen()
            self.assertTrue(self.book.reconciliation_guarded())
            self.mgr.sync(now=at(2))
            self.mgr.sync(now=at(3))
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertTrue(self.book.reconciliation_guarded())

    def test_ordinary_cancel_preserves_mismatched_zero_fill_hold(self):
        import sqlite3
        from contextlib import closing

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute("UPDATE buy_intents SET stop_price=? WHERE id=?",
                           ("47", KEY))
        self.reopen()
        with self.assertRaisesRegex(ValueError, "LOCAL_REJECTION_RESERVATION_DIVERGENCE"):
            self.mgr.cancel(KEY, now=at(1))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertTrue(self.book.reconciliation_guarded())

    def test_ordinary_expiry_preserves_hold_on_missing_client_evidence(self):
        from unittest.mock import patch

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        with patch.object(self.venue, "order_by_client", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.expire_session(at=at(100))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(101))
            self.mgr.sync(now=at(102))
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def _partial_terminal_fixture(self, status, *, settle_book=True):
        # PaperBrokerAdapter only matches full orders. These are explicitly
        # asserted synthetic partial receipts, not actual adapter executions.
        from alphora.broker.base import FillEvent
        self.mgr.execute_entry(self.entry(), self.account(), fee_budget=D("10"),
                               recon=self.recon(), now=at(), reconciled=True)
        venue = self.venue.order_by_client(KEY)
        fill = FillEvent("test-partial", venue.broker_order_id, KEY, "SPY", "BUY",
                         40, D("49"), D("2"), at(1))
        self.ledger.record_fill(KEY, fill.fill_id, fill.qty, fill.price,
                                fee=fill.fee, occurred_at=fill.occurred_at, now=at(1))
        if settle_book:
            self.book.record_hypothetical_fill(KEY, fill.fill_id, fill.qty,
                                               fill.price, fee=fill.fee)
        self.assertEqual(self.book.snapshot().reserved_cash,
                         D("3008") if settle_book else D("5010"))
        return replace(venue, status=status, filled=40, avg_fill_price=D("49")), fill

    def test_partial_cancel_mismatched_terms_retains_remaining_hold(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        venue, fill = self._partial_terminal_fixture("CANCELLED")
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute("UPDATE buy_intents SET stop_price='47' WHERE id=?", (KEY,))
        self.reopen()
        before = self.book.snapshot()
        accepted = self.ledger.fills(KEY)
        original_order = self.ledger.get(KEY)
        original_rows = self.ledger._transaction_rows()
        self.assertEqual(original_order.status, "PARTIALLY_FILLED")
        self.assertEqual(tuple(f.fill_id for f in accepted), (fill.fill_id,))
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(fill,)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            for moment in (at(2), at(3)):
                with self.assertRaisesRegex(ValueError, "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=moment)
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
                self.reopen()
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
        self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("3008"))
        self.assertEqual(self.book.snapshot().cash, D("98038"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 40, D("1962")),))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_partial_expiry_interrupted_release_recovers_exactly_once(self):
        from unittest.mock import patch

        venue, fill = self._partial_terminal_fixture("EXPIRED")
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(fill,)):
            with patch.object(self.book, "cancel_remaining", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    self.mgr.sync(now=at(2))
            self.reopen()
            self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
            self.assertEqual(self.book.snapshot().reserved_cash, D("3008"))
            with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
                self.mgr.sync(now=at(3))
                self.mgr.sync(now=at(4))
        self.reopen()
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("98038"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 40, D("1962")),))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_partial_expiry_mismatched_book_fill_id_retains_hold(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        venue, fill = self._partial_terminal_fixture("EXPIRED")
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute("UPDATE hypothetical_fills SET id='other-partial' WHERE id=?",
                           (fill.fill_id,))
        self.reopen()
        before = self.book.snapshot()
        accepted = self.ledger.fills(KEY)
        original_order = self.ledger.get(KEY)
        original_rows = self.ledger._transaction_rows()
        self.assertEqual(original_order.status, "PARTIALLY_FILLED")
        self.assertEqual(tuple(f.fill_id for f in accepted), (fill.fill_id,))
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(fill,)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            for moment in (at(2), at(3)):
                with self.assertRaisesRegex(ValueError, "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=moment)
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
                self.reopen()
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
        self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("3008"))
        self.assertEqual(self.book.snapshot().cash, D("98038"))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_partial_expiry_missing_book_receipt_is_not_guessed(self):
        from unittest.mock import patch

        venue, fill = self._partial_terminal_fixture("EXPIRED", settle_book=False)
        before = self.book.snapshot()
        accepted = self.ledger.fills(KEY)
        original_order = self.ledger.get(KEY)
        original_rows = self.ledger._transaction_rows()
        self.assertEqual(original_order.status, "PARTIALLY_FILLED")
        self.assertEqual(tuple(f.fill_id for f in accepted), (fill.fill_id,))
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(fill,)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            for moment in (at(2), at(3)):
                with self.assertRaisesRegex(ValueError, "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=moment)
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
                self.reopen()
                self.assertEqual(self.ledger.get(KEY), original_order)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.ledger._transaction_rows(), original_rows)
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")
        self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5010"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def _exercise_mixed_partial_terminal(self, conflict):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        venue, prior = self._partial_terminal_fixture(
            "EXPIRED", settle_book=conflict != "missing")
        if conflict in ("terms", "substituted"):
            with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
                with db:
                    if conflict == "terms":
                        db.execute("UPDATE buy_intents SET stop_price='47' WHERE id=?",
                                   (KEY,))
                    else:
                        db.execute("UPDATE hypothetical_fills SET id='other-partial' "
                                   "WHERE id=?", (prior.fill_id,))
        self.reopen()
        before = self.book.snapshot()
        fresh = FillEvent("test-new-partial", venue.broker_order_id, KEY,
                          "SPY", "BUY", 20, D("49"), D("1"), at(2))
        venue = replace(venue, filled=60)
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(prior, fresh)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            if conflict:
                accepted_rows = None
                accepted_order = None
                accepted_fills = None
                for moment in (at(3), at(4)):
                    with self.assertRaisesRegex(ValueError,
                                                "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                        self.mgr.sync(now=moment)
                    self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
                    if accepted_rows is None:
                        accepted_rows = self.ledger._transaction_rows()
                        accepted_order = self.ledger.get(KEY)
                        accepted_fills = self.ledger.fills(KEY)
                    self.assertEqual(self.ledger._transaction_rows(), accepted_rows)
                    self.reopen()
                    self.assertEqual(self.ledger._transaction_rows(), accepted_rows)
                    self.assertEqual(self.ledger.get(KEY), accepted_order)
                    self.assertEqual(self.ledger.fills(KEY), accepted_fills)
                    self.assertEqual(self.book._guard_state()[0], "FATAL")
                    after = self.book.snapshot()
                    self.assertEqual(after.cash, before.cash)
                    self.assertEqual(after.reserved_cash, before.reserved_cash)
                    self.assertEqual(after.positions, before.positions)
                    self.assertTrue(self.book.reconciliation_guarded())
            else:
                self.mgr.sync(now=at(3))
                self.reopen()
                self.mgr.sync(now=at(4))
                self.assertEqual(self.book.snapshot().cash, D("97057"))
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(self.book.snapshot().positions,
                                 (("SPY", 60, D("2943")),))
            accepted = self.ledger.fills(KEY)
            self.assertEqual(len(accepted), 2)
            self.assertEqual({(f.fill_id, f.qty, f.price, f.fee) for f in accepted},
                             {(f.fill_id, f.qty, f.price, f.fee) for f in (prior, fresh)})
            self.assertEqual(self.ledger.get(KEY).filled, 60)
            self.assertEqual(self.ledger.get(KEY).status,
                             "PARTIALLY_FILLED" if conflict else "EXPIRED")
            if conflict:
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")

    def test_mixed_partial_terminal_matching_batch(self):
        self._exercise_mixed_partial_terminal(None)

    def test_mixed_partial_terminal_mismatched_terms_no_book_mutation(self):
        self._exercise_mixed_partial_terminal("terms")

    def test_mixed_partial_terminal_substituted_receipt_no_book_mutation(self):
        self._exercise_mixed_partial_terminal("substituted")

    def test_mixed_partial_terminal_missing_receipt_no_book_mutation(self):
        self._exercise_mixed_partial_terminal("missing")


    def _exercise_all_new_partial_terminal(self, conflict):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        self.mgr.execute_entry(self.entry(), self.account(), fee_budget=D("10"),
                               recon=self.recon(), now=at(), reconciled=True)
        venue = self.venue.order_by_client(KEY)
        prior = FillEvent("all-new-first", venue.broker_order_id, KEY,
                          "SPY", "BUY", 40, D("49"), D("2"), at(1))
        fresh = FillEvent("all-new-second", venue.broker_order_id, KEY,
                          "SPY", "BUY", 20, D("49"), D("1"), at(2))
        venue = replace(venue, status="EXPIRED", filled=60,
                        avg_fill_price=D("49"))
        if conflict == "terms":
            with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
                with db:
                    db.execute("UPDATE buy_intents SET stop_price='47' WHERE id=?",
                               (KEY,))
        elif conflict == "prefix":
            self.book.record_hypothetical_fill(KEY, "unexpected-prefix", 40,
                                               D("49"), fee=D("2"))
        self.reopen()
        before = self.book.snapshot()
        self.assertEqual(self.ledger.fills(KEY), ())
        original = self.book._record_buy_fill_locked

        def second_write_fault(intent_id, fill_id, *args, **kwargs):
            if fill_id == fresh.fill_id:
                raise OSError("second book write interrupted")
            return original(intent_id, fill_id, *args, **kwargs)

        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(prior, fresh)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            if conflict:
                if conflict == "second-write":
                    with patch.object(self.book, "_record_buy_fill_locked",
                                      side_effect=second_write_fault):
                        with self.assertRaisesRegex(OSError, "second book write interrupted"):
                            self.mgr.sync(now=at(3))
                else:
                    with self.assertRaisesRegex(ValueError,
                                                "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                        self.mgr.sync(now=at(3))
                self.reopen()
                after = self.book.snapshot()
                self.assertEqual((after.cash, after.reserved_cash, after.positions),
                                 (before.cash, before.reserved_cash, before.positions))
                self.assertTrue(self.book.reconciliation_guarded())
                self.assertEqual(len(self.ledger.fills(KEY)), 2)
                self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
                accepted_rows = self.ledger._transaction_rows()
                accepted_order = self.ledger.get(KEY)
                accepted_fills = self.ledger.fills(KEY)
                with self.assertRaisesRegex(ValueError,
                                            "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=at(4))
                self.assertEqual(self.ledger._transaction_rows(), accepted_rows)
                self.reopen()
                self.assertEqual(self.ledger._transaction_rows(), accepted_rows)
                self.assertEqual(self.ledger.get(KEY), accepted_order)
                self.assertEqual(self.ledger.fills(KEY), accepted_fills)
                after = self.book.snapshot()
                self.assertEqual((after.cash, after.reserved_cash, after.positions),
                                 (before.cash, before.reserved_cash, before.positions))
                self.assertTrue(self.book.reconciliation_guarded())
            else:
                self.mgr.sync(now=at(3))
                self.reopen()
                self.mgr.sync(now=at(4))
                self.assertEqual(self.book.snapshot().cash, D("97057"))
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(self.book.snapshot().positions,
                                 (("SPY", 60, D("2943")),))
            accepted = self.ledger.fills(KEY)
            self.assertEqual(len(accepted), 2)
            self.assertEqual({(f.fill_id, f.qty, f.price, f.fee) for f in accepted},
                             {(f.fill_id, f.qty, f.price, f.fee) for f in (prior, fresh)})
            self.assertEqual(self.ledger.get(KEY).filled, 60)
            self.assertEqual(self.ledger.get(KEY).status,
                             "PARTIALLY_FILLED" if conflict else "EXPIRED")
            if conflict:
                self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                self.assertEqual(self.book._guard_state()[0], "FATAL")

    def test_all_new_partial_terminal_matching_batch(self):
        self._exercise_all_new_partial_terminal(None)

    def test_all_new_partial_terminal_mismatched_terms_no_book_mutation(self):
        self._exercise_all_new_partial_terminal("terms")

    def test_all_new_partial_terminal_unexpected_book_prefix_no_mutation(self):
        self._exercise_all_new_partial_terminal("prefix")

    def test_all_new_partial_terminal_second_book_write_rolls_back_batch(self):
        self._exercise_all_new_partial_terminal("second-write")

    def _exercise_mixed_terminal_ledger_ahead_quarantine(self, status):
        """Legacy recovery must retain accepted obligations if book posting fails.

        Reopening the book and ledger is not a cold venue restart. The
        independent financial authority must eventually resolve this gap;
        do not infer settlement or release from the legacy stores alone.
        """
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        venue, prior = self._partial_terminal_fixture(status)
        fresh = FillEvent("mixed-terminal-interrupted", venue.broker_order_id,
                          KEY, "SPY", "BUY", 20, D("49"), D("1"), at(2))
        venue = replace(venue, filled=60)
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("98038"))
        self.assertEqual(before.reserved_cash, D("3008"))
        # FATAL is intentionally reflected in the public halted snapshot;
        # every other financial field must remain byte-for-value unchanged.
        self.assertFalse(before.halted)
        quarantined = replace(before, halted=True)
        original = self.book._record_buy_fill_locked

        def interrupted(intent_id, fill_id, *args, **kwargs):
            if fill_id == fresh.fill_id:
                # Fail after the book mutation, before its commit.
                original(intent_id, fill_id, *args, **kwargs)
                raise OSError("mixed terminal book write interrupted")
            return original(intent_id, fill_id, *args, **kwargs)

        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "order_by_client", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(prior, fresh)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")), \
                patch.object(self.venue, "cancel", side_effect=AssertionError("unexpected cancel")):
            with patch.object(self.book, "_record_buy_fill_locked",
                              side_effect=interrupted):
                with self.assertRaisesRegex(OSError, "mixed terminal book write interrupted"):
                    self.mgr.sync(now=at(3))
            self.reopen()
            self.assertEqual(self.ledger.get(KEY).filled, 60)
            accepted = self.ledger.fills(KEY)
            self.assertEqual({f.fill_id for f in accepted},
                             {prior.fill_id, fresh.fill_id})
            self.assertEqual(self.book.snapshot(), quarantined)
            self.assertEqual(self.book._guard_state()[0], "FATAL")
            # First exercise the new rejected transition, without inventing
            # terminal authority from accepted fill evidence.
            accepted_rows = self.ledger._transaction_rows()
            accepted_order = self.ledger.get(KEY)
            self.assertEqual(accepted_order.status, "PARTIALLY_FILLED")
            with self.assertRaisesRegex(ValueError, "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                self.mgr.sync(now=at(4))
            self.reopen()
            self.assertEqual(self.ledger.get(KEY), accepted_order)
            self.assertEqual(self.ledger._transaction_rows(), accepted_rows)
            self.assertEqual(self.ledger.fills(KEY), accepted)
            self.assertEqual(self.book.snapshot(), quarantined)
            self.assertEqual(self.book._guard_state()[0], "FATAL")

            # Explicit historical crash fixture: legacy ledger publication
            # was ahead of book settlement. This is not a manager action or
            # authority for release. Retain the original recovery negative.
            if status == "CANCELLED":
                self.ledger.request_cancel(KEY, now=at(5))
                self.ledger.mark_cancelled(KEY, now=at(5))
            else:
                self.ledger.mark_expired(KEY, now=at(5))
            self.reopen()
            historical_rows = self.ledger._transaction_rows()
            historical_order = self.ledger.get(KEY)
            for moment in (at(6), at(7)):
                with self.assertRaisesRegex(ValueError,
                                            "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                    self.mgr.sync(now=moment)
                self.reopen()
                self.assertEqual(self.ledger.get(KEY).status, status)
                self.assertEqual(self.ledger.get(KEY), historical_order)
                self.assertEqual(self.ledger._transaction_rows(), historical_rows)
                self.assertEqual(self.ledger.get(KEY).filled, 60)
                self.assertEqual(self.ledger.fills(KEY), accepted)
                self.assertEqual(self.book.snapshot(), quarantined)
                self.assertEqual(self.book._guard_state()[0], "FATAL")

    def test_mixed_cancel_ledger_ahead_retains_obligation_after_restart(self):
        self._exercise_mixed_terminal_ledger_ahead_quarantine("CANCELLED")

    def test_mixed_expiry_ledger_ahead_retains_obligation_after_restart(self):
        self._exercise_mixed_terminal_ledger_ahead_quarantine("EXPIRED")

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


    def test_wrong_positive_ack_keeps_true_accepted_order_recoverable(self):
        from unittest.mock import patch
        cert = self.recon()
        dispatch = self.venue.dispatch
        def wrong_id(req, *, client_order_id):
            actual = dispatch(req, client_order_id=client_order_id)
            return replace(actual, broker_order_id="paper-99999999")
        with patch.object(self.venue, "dispatch", side_effect=wrong_id):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_IDENTITY_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        actual = self.venue.order_by_client(KEY)
        self.assertIsNotNone(actual)
        self.assertEqual(actual.broker_order_id, "paper-00000001")
        self.reopen()
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("SENT", None, 0))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(1))
            self.mgr.sync(now=at(2))
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("ACKED", actual.broker_order_id, 0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(len(self.venue.open_orders()), 1)
        self.assertTrue(self.book.reconciliation_guarded())

    def test_positive_ack_without_venue_order_retains_sent_hold(self):
        from unittest.mock import patch
        cert = self.recon()
        fabricated = DispatchAck(KEY, "paper-99999999", True, "ACCEPTED")
        with patch.object(self.venue, "dispatch", return_value=fabricated):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_IDENTITY_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        self.reopen()
        view = self.ledger.get(KEY)
        self.assertEqual((view.status, view.broker_order_id, view.filled),
                         ("SENT", None, 0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertIsNone(self.venue.order_by_client(KEY))

    def test_fill_between_ack_order_and_receipt_reads_is_recoverable(self):
        from unittest.mock import patch
        cert = self.recon()
        lookup = self.venue.order_by_client
        def stale_lookup(key):
            observed = lookup(key)
            self.assertIsNotNone(observed)
            self.assertEqual(observed.filled, 0)
            self.assertEqual(len(self.venue.advance({"SPY": D("49")}, at=at(1))), 1)
            return observed
        with patch.object(self.venue, "order_by_client", side_effect=stale_lookup):
            with self.assertRaisesRegex(RuntimeError, "VENUE_ACK_IDENTITY_DIVERGENCE"):
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertTrue(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(2))
            self.mgr.sync(now=at(3))
        self.reopen()
        self.assertEqual((self.ledger.get(KEY).status, self.ledger.get(KEY).filled), ("FILLED", 100))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D("4900")),))
        self.assertTrue(self.book.reconciliation_guarded())

    def test_cancel_after_positive_preflight_then_interrupted_terminal_release(self):
        from unittest.mock import patch
        cert = self.recon()
        def cancel_before_ack(*args, **kwargs):
            actual = self.venue.order_by_client(KEY)
            self.assertEqual(self.venue.cancel(actual.broker_order_id).status, "CANCELLED")
            raise OSError("injected pre-ACK write interruption")
        with patch.object(self.ledger, "mark_acked", side_effect=cancel_before_ack):
            with self.assertRaisesRegex(OSError, "pre-ACK write interruption"):
                self.mgr.execute_entry(self.entry(), self.account(), recon=cert,
                                       now=at(), reconciled=True)
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.book, "cancel_remaining", side_effect=OSError("terminal release interrupted")):
            with self.assertRaisesRegex(OSError, "terminal release interrupted"):
                self.mgr.sync(now=at(2))
        self.reopen()
        # Legacy separate transactions cut point; atomic owner may roll back.
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(3))
            self.mgr.sync(now=at(4))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "CANCELLED")
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, ())

    def test_expiry_release_interrupted_recovers_without_redispatch(self):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(), recon=self.recon(),
                               now=at(), reconciled=True)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("expiry release interrupted")):
            with self.assertRaisesRegex(OSError, "expiry release interrupted"):
                self.mgr.expire_session(at=at(100))
        self.reopen()
        self.assertEqual(self.venue.order_by_client(KEY).status, "EXPIRED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            self.mgr.sync(now=at(101))
            self.mgr.sync(now=at(102))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
        self.assertEqual(self.ledger.fills(KEY), ())
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().positions, ())

    def test_terminal_hold_replay_retains_cash_on_missing_client_evidence(self):
        from unittest.mock import patch
        self.mgr.execute_entry(self.entry(), self.account(), recon=self.recon(),
                               now=at(), reconciled=True)
        with patch.object(self.book, "cancel_remaining",
                          side_effect=OSError("expiry release interrupted")):
            with self.assertRaisesRegex(OSError, "expiry release interrupted"):
                self.mgr.expire_session(at=at(100))
        self.reopen()
        with patch.object(self.venue, "order_by_client", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VENUE_TERMINAL_HOLD_DIVERGENCE"):
                self.mgr.sync(now=at(101))
        self.reopen()
        self.assertEqual(self.ledger.get(KEY).status, "EXPIRED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.reconciliation_guarded())

    def _assert_ordinary_buy_hold_identity(self, field, value, *, partial=False):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        self.assertIn(field, ("symbol", "qty", "stop_price"))
        with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
            with db:
                db.execute(f"UPDATE buy_intents SET {field}=? WHERE id=?",
                           (value, KEY))
        self.reopen()
        before = self.book.snapshot()
        self.assertFalse(before.halted)
        self.assertEqual(self.ledger.fills(KEY), ())
        if partial:
            # Explicit synthetic partial receipt; local venue normally fills
            # the whole order. The book price/fee are otherwise admissible.
            venue = self.venue.order_by_client(KEY)
            fill = FillEvent("ordinary-partial", venue.broker_order_id, KEY,
                             "SPY", "BUY", 40, D("49"), D("0"), at(1))
            observed = replace(venue, status="PARTIALLY_FILLED", filled=40,
                               avg_fill_price=D("49"))
            with patch.object(self.venue, "order_status", return_value=observed), \
                    patch.object(self.venue, "fills", return_value=(fill,)):
                for moment in (at(1), at(2)):
                    with self.assertRaisesRegex(
                            ValueError, "^TERMINAL_BUY_RESERVATION_DIVERGENCE$"):
                        self.mgr.sync(now=moment)
        else:
            with self.assertRaisesRegex(
                    ValueError, "^TERMINAL_BUY_RESERVATION_DIVERGENCE$"):
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        ledger = self.ledger.get(KEY)
        self.assertEqual((ledger.status, ledger.filled),
                         ("PARTIALLY_FILLED", 40) if partial else ("FILLED", 100))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.reopen()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_ordinary_full_buy_rejects_wrong_book_symbol(self):
        self._assert_ordinary_buy_hold_identity("symbol", "QQQ")

    def test_ordinary_full_buy_rejects_wrong_book_quantity(self):
        self._assert_ordinary_buy_hold_identity("qty", 101)

    def test_ordinary_partial_buy_rejects_wrong_book_stop(self):
        self._assert_ordinary_buy_hold_identity("stop_price", "47", partial=True)

    def test_ordinary_partial_buy_interrupted_write_replays_once(self):
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        self.mgr.execute_entry(self.entry(), self.account(), fee_budget=D("10"),
                               recon=self.recon(), now=at(), reconciled=True)
        venue = self.venue.order_by_client(KEY)
        fill = FillEvent("ordinary-partial", venue.broker_order_id, KEY,
                         "SPY", "BUY", 40, D("49"), D("2"), at(1))
        observed = replace(venue, status="PARTIALLY_FILLED", filled=40,
                           avg_fill_price=D("49"))
        before = self.book.snapshot()
        with patch.object(self.venue, "order_status", return_value=observed), \
                patch.object(self.venue, "fills", return_value=(fill,)):
            with patch.object(self.book, "record_hypothetical_fill",
                              side_effect=OSError("ordinary book write interrupted")):
                with self.assertRaisesRegex(OSError, "ordinary book write interrupted"):
                    self.mgr.sync(now=at(1))
            self.assertEqual(self.ledger.get(KEY).status, "PARTIALLY_FILLED")
            self.assertEqual(len(self.ledger.fills(KEY)), 1)
            self.assertEqual(self.book.snapshot(), before)
            self.reopen()
            with patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
                self.mgr.sync(now=at(2))
                settled = self.book.snapshot()
                self.mgr.sync(now=at(3))
            self.assertEqual(self.book.snapshot(), settled)
        self.reopen()
        self.assertEqual(self.book.snapshot(), settled)
        self.assertEqual(settled.cash, D("98038"))
        self.assertEqual(settled.reserved_cash, D("3008"))
        self.assertEqual(settled.positions, (("SPY", 40, D("1962")),))
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def test_ordinary_buy_identity_and_guard_failure_preserve_both_causes(self):
        from unittest.mock import patch
        from alphora.broker.manager import BuySettlementGuardPersistenceError

        self.mgr.execute_entry(self.entry(), self.account(),
                               recon=self.recon(), now=at(), reconciled=True)
        before = self.book.snapshot()
        mismatch = ValueError("TERMINAL_BUY_RESERVATION_DIVERGENCE")
        guard_failure = OSError("injected guard write failure")
        with patch.object(self.book, "record_hypothetical_fill", side_effect=mismatch), \
                patch.object(self.book, "finish_reconciliation", side_effect=guard_failure):
            with self.assertRaises(BuySettlementGuardPersistenceError) as caught:
                self.mgr.advance({"SPY": D("49")}, at=at(1))
        self.assertIs(caught.exception.settlement_error, mismatch)
        self.assertIs(caught.exception.persistence_error, guard_failure)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger.get(KEY).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(KEY)), 1)

    def _exercise_ordinary_receipt_set(self, *, full, substituted=False,
                                       interrupted=False):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from alphora.broker.base import FillEvent

        venue, prior = self._partial_terminal_fixture(
            "PARTIALLY_FILLED", settle_book=substituted or not interrupted)
        if substituted:
            with closing(sqlite3.connect(Path(self.tmp.name) / "book.sqlite")) as db:
                with db:
                    db.execute("UPDATE hypothetical_fills SET id='substituted-prior' "
                               "WHERE id=?", (prior.fill_id,))
        self.reopen()
        before = self.book.snapshot()
        new_qty = 60 if full else 20
        fresh = FillEvent("ordinary-fresh", venue.broker_order_id, KEY, "SPY",
                          "BUY", new_qty, D("49"), D("3" if full else "1"), at(2))
        venue = replace(venue, status="FILLED" if full else "PARTIALLY_FILLED",
                        filled=40 + new_qty)
        with patch.object(self.venue, "order_status", return_value=venue), \
                patch.object(self.venue, "fills", return_value=(prior, fresh)), \
                patch.object(self.venue, "dispatch", side_effect=AssertionError("redispatch")):
            if substituted:
                for moment in (at(3), at(4)):
                    with self.assertRaisesRegex(ValueError,
                                                "TERMINAL_BUY_RESERVATION_DIVERGENCE"):
                        self.mgr.sync(now=moment)
                    self.reopen()
                    self.assertEqual(self.book.snapshot(), replace(before, halted=True))
                    self.assertTrue(self.book.reconciliation_guarded())
            else:
                if interrupted:
                    original = OfflineReservations._record_buy_fill_locked
                    def fail_second(book, intent_id, fill_id, *args, **kwargs):
                        if fill_id == fresh.fill_id:
                            raise OSError("second receipt write interrupted")
                        return original(book, intent_id, fill_id, *args, **kwargs)
                    with patch.object(OfflineReservations, "_record_buy_fill_locked",
                                      fail_second):
                        with self.assertRaisesRegex(OSError, "second receipt write interrupted"):
                            self.mgr.sync(now=at(3))
                    self.assertEqual(self.book.snapshot(), before)
                    self.assertEqual(len(self.ledger.fills(KEY)), 2)
                    self.reopen()
                self.mgr.sync(now=at(4))
                settled = self.book.snapshot()
                self.reopen()
                self.mgr.sync(now=at(5))
                self.assertEqual(self.book.snapshot(), settled)
                self.assertEqual(settled.cash, D("95095" if full else "97057"))
                self.assertEqual(settled.reserved_cash, D("0" if full else "2007"))
                self.assertEqual(settled.positions,
                                 (("SPY", 100 if full else 60,
                                   D("4905" if full else "2943")),))
            self.assertEqual(len(self.ledger.fills(KEY)), 2)
            self.assertEqual(self.ledger.get(KEY).status,
                             "FILLED" if full else "PARTIALLY_FILLED")

    def test_ordinary_partial_substituted_receipt_set_no_debit(self):
        self._exercise_ordinary_receipt_set(full=False, substituted=True)

    def test_ordinary_full_substituted_receipt_set_no_debit(self):
        self._exercise_ordinary_receipt_set(full=True, substituted=True)

    def test_ordinary_partial_matching_receipt_set(self):
        self._exercise_ordinary_receipt_set(full=False)

    def test_ordinary_full_batch_rollback_and_ledger_ahead_recovery(self):
        self._exercise_ordinary_receipt_set(full=True, interrupted=True)

    def test_ordinary_partial_batch_rollback_and_ledger_ahead_recovery(self):
        self._exercise_ordinary_receipt_set(full=False, interrupted=True)


if __name__ == "__main__":
    unittest.main()
