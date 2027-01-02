"""Reconciliation severity model: CLEAN/WARN/FATAL diff classification."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
from pathlib import Path
from unittest.mock import patch

from alphora.broker.base import DispatchRequest
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile, Reconciliation
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
KEY = "a" * 64


def at(seconds=0):
    return T0 + timedelta(seconds=seconds)


def kinds(recon):
    return {d.kind for d in recon.diffs}


class ReconcileTests(unittest.TestCase):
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

    def account(self):
        return PaperAccount(D("100000"), D("100000"),
                            self.book.snapshot().cash, D("0"), "2026-11-02")

    def recon(self, **kw):
        return reconcile(self.book, self.ledger, self.venue, at=at(), **kw)

    def enter(self, key=KEY, qty="100", price="50", stop="48", symbol="SPY"):
        plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                         BuyProposal(symbol, D(qty), D(price), D(stop)), key)
        return self.mgr.execute_entry(plan, self.account(),
                                      recon=self.recon(), now=at(),
                                      reconciled=True)

    def test_clean_empty_state(self):
        recon = self.recon()
        self.assertEqual(recon.status, "CLEAN")
        self.assertEqual(recon.diffs, ())
        self.assertEqual(recon.session_id, "2026-11-02")

    def test_direct_clean_inspection_is_guarded_and_releases_own_token(self):
        original = self.venue.account_snapshot

        def guarded_snapshot():
            self.assertTrue(self.book.reconciliation_guarded())
            return original()

        with patch.object(self.venue, "account_snapshot", side_effect=guarded_snapshot) as read:
            self.assertEqual(self.recon().status, "CLEAN")
            self.assertEqual(read.call_count, 1)
        self.assertFalse(self.book.reconciliation_guarded())
        self.assertFalse(self.book.snapshot().halted)
        self.enter()  # healthy legacy positive control; not enrolled authority

    def test_direct_unknown_verdict_retains_guard_on_reopen(self):
        from dataclasses import replace
        before = self.book.snapshot()
        valid = self.recon()
        with patch("alphora.reconcile._observe_reconciliation",
                   return_value=replace(valid, status="UNKNOWN")), \
                patch.object(self.book, "finish_reconciliation",
                             wraps=self.book.finish_reconciliation) as finish:
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_VERDICT_UNVERIFIED"):
                self.recon()
            finish.assert_not_called()
        reopened = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                       session_id=before.session_id,
                                       storage_mode="reopen")
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
            self.assertEqual(reopened.snapshot().cash, before.cash)
            self.assertEqual(reopened.snapshot().pending, before.pending)
            self.assertEqual(self.ledger.orders(), ())
        finally:
            reopened.close()

    def test_direct_inconsistent_verdict_retains_guard_on_reopen(self):
        from dataclasses import replace
        from alphora.reconcile import Diff

        fatal = Diff("FATAL", "CASH_MISMATCH", "synthetic")
        warn = Diff("WARN", "CASH_DRIFT", "synthetic")
        cases = (
            {"diffs": (fatal,)},
            {"status": "WARN", "diffs": (fatal,)},
            {"diffs": (warn,)},
            {"status": "FATAL", "diffs": (warn,)},
            {"status": "WARN"},
            {"diffs": (Diff("UNKNOWN", "synthetic", "synthetic"),)},
            {"diffs": [warn]},
            {"diffs": (object(),)},
            {"book_cash": D("Infinity")},
            {"venue_cash": D("NaN")},
            {"venue_cash": 100000},
            {"venue_cash": D("99999.99")},
            {"book_cash": D("99999.99")},
            {"venue_cash": D("97000"), "status": "WARN",
             "diffs": (Diff("WARN", "LOST_ACK", "synthetic"),)},
            {"venue_cash": D("97000"), "status": "FATAL",
             "diffs": (Diff("FATAL", "POSITION_MISMATCH", "synthetic"),)},
            {"venue_cash": D("97000"), "status": "WARN",
             "diffs": (Diff("WARN", "CASH_MISMATCH", "synthetic"),)},
            {"open_order_count": -1},
            {"open_order_count": True},
        )
        for changes in cases:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                book = OfflineReservations(root / "book.sqlite", session_id="2026-11-02")
                ledger = OrderLedger(root / "orders.sqlite", session_id="2026-11-02")
                try:
                    venue = PaperBrokerAdapter()
                    valid = reconcile(book, ledger, venue, at=at())
                    before = book.snapshot()
                    with patch("alphora.reconcile._observe_reconciliation",
                               return_value=replace(valid, **changes)), \
                            patch.object(book, "finish_reconciliation",
                                         wraps=book.finish_reconciliation) as finish:
                        with self.assertRaisesRegex(ValueError, "RECONCILIATION_VERDICT_UNVERIFIED"):
                            reconcile(book, ledger, venue, at=at())
                        finish.assert_not_called()
                    reopened = OfflineReservations(root / "book.sqlite",
                                                   session_id=before.session_id,
                                                   storage_mode="reopen")
                    try:
                        self.assertTrue(reopened.reconciliation_guarded())
                        self.assertTrue(reopened.snapshot().halted)
                        self.assertEqual(reopened.snapshot().cash, before.cash)
                        self.assertEqual(reopened.snapshot().pending, before.pending)
                        self.assertEqual(ledger.orders(), ())
                    finally:
                        reopened.close()
                finally:
                    ledger.close()
                    book.close()

    def test_direct_interrupted_inspection_retains_guard_on_reopen(self):
        before = self.book.snapshot()
        with patch.object(self.venue, "account_snapshot",
                          side_effect=RuntimeError("INJECTED_DIRECT_READ")):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_DIRECT_READ"):
                self.recon()
        reopened = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                       session_id=before.session_id,
                                       storage_mode="reopen")
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
            self.assertEqual(reopened.snapshot().cash, before.cash)
            self.assertEqual(reopened.snapshot().pending, before.pending)
            with patch.object(self.venue, "account_snapshot") as read:
                with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                    reconcile(reopened, self.ledger, self.venue, at=at())
                read.assert_not_called()
            self.assertEqual(self.ledger.orders(), ())
        finally:
            reopened.close()

    def test_direct_fatal_verdict_requires_publication_and_retains_guard_on_failure(self):
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 5, D("10")),
                            client_order_id="z" * 64)
        with patch.object(self.book, "finish_reconciliation",
                          side_effect=RuntimeError("INJECTED_DIRECT_VERDICT")) as finish:
            with self.assertRaisesRegex(RuntimeError, "INJECTED_DIRECT_VERDICT"):
                self.recon()
            self.assertTrue(finish.call_args.kwargs["fatal"])
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(self.book.snapshot().pending, ())

    def test_direct_fatal_is_latched_before_return(self):
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 5, D("10")),
                            client_order_id="z" * 64)
        self.assertEqual(self.recon().status, "FATAL")
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertTrue(self.book.snapshot().halted)
        with patch.object(self.venue, "account_snapshot") as read:
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                self.recon()
            read.assert_not_called()

    def test_clean_after_settled_entry(self):
        self.enter()
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        recon = self.recon()
        self.assertEqual(recon.status, "CLEAN")
        self.assertEqual(recon.book_cash, recon.venue_cash)

    def test_acked_open_order_is_clean(self):
        self.enter()
        self.assertEqual(self.recon().status, "CLEAN")

    def test_unsettled_venue_fill_warns_then_heals(self):
        self.enter()
        self.venue.advance({"SPY": D("49")}, at=at(1))  # venue fills, unsynced
        recon = self.recon()
        self.assertEqual(recon.status, "WARN")
        self.assertIn("UNSETTLED_FILLS", kinds(recon))
        self.mgr.sync(now=at(2))
        self.assertEqual(self.recon().status, "CLEAN")

    def test_created_order_warns_undelivered(self):
        self.book.reserve_buy(KEY, self.account(),
                              BuyProposal("SPY", D("10"), D("50"), D("48")),
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=10,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        recon = self.recon()
        self.assertEqual(recon.status, "WARN")
        self.assertIn("UNDELIVERED_INTENT", kinds(recon))
        self.mgr.cancel(KEY, now=at(1))
        self.assertEqual(self.recon().status, "CLEAN")

    def test_sent_order_warns_lost_ack(self):
        self.book.reserve_buy(KEY, self.account(),
                              BuyProposal("SPY", D("10"), D("50"), D("48")),
                              reconciled=True)
        self.ledger.create(KEY, symbol="SPY", side="BUY", qty=10,
                           limit_price=D("50"), stop_price=D("48"), now=at())
        self.ledger.mark_sent(KEY, now=at(1))
        recon = self.recon()
        self.assertEqual(recon.status, "WARN")
        self.assertIn("LOST_ACK", kinds(recon))
        self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}", self.mgr.sync(now=at(2)))
        self.assertEqual(self.recon().status, "WARN")
        self.assertIn("LOST_ACK", kinds(self.recon()))
        self.assertEqual(self.book.snapshot().reserved_cash, D("500"))

    def test_cancel_pending_warns_in_flight(self):
        self.enter()
        self.ledger.request_cancel(KEY, now=at(1))  # venue not yet cancelled
        recon = self.recon()
        self.assertEqual(recon.status, "WARN")
        self.assertIn("CANCEL_IN_FLIGHT", kinds(recon))
        self.venue.cancel("paper-00000001")
        recon = self.recon()
        self.assertEqual(recon.status, "WARN")  # venue dead, ledger pending
        self.mgr.sync(now=at(2))
        self.assertEqual(self.recon().status, "CLEAN")

    def test_unknown_venue_order_is_fatal(self):
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 5, D("10")),
                            client_order_id="z" * 64)
        recon = self.recon()
        self.assertEqual(recon.status, "FATAL")
        self.assertIn("VENUE_ORDER_UNKNOWN", kinds(recon))
        self.assertIn("RESERVED_MISMATCH", kinds(recon))

    def test_venue_position_divergence_is_fatal(self):
        self.enter()
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        # Venue gains a position the book never recorded.
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 10, D("10")),
                            client_order_id="z" * 64)
        # Keep SPY freshly marked too: missing held marks are now a hard
        # valuation error, not a valid reconciliation certificate.
        self.venue.advance({"QQQ": D("10"), "SPY": D("49")}, at=at(2))
        recon = self.recon()
        self.assertEqual(recon.status, "FATAL")
        self.assertIn("POSITION_MISMATCH", kinds(recon))
        self.assertIn("CASH_MISMATCH", kinds(recon))

    def test_ledger_terminal_but_venue_still_open_is_fatal(self):
        self.enter()
        # Ledger reaches CANCELLED while the venue keeps the order working.
        self.ledger.request_cancel(KEY, now=at(1))
        self.ledger.mark_cancelled(KEY, now=at(2))
        recon = self.recon()
        self.assertEqual(recon.status, "FATAL")
        self.assertIn("STALE_VENUE_ORDER", kinds(recon))

    def test_tampered_book_cash_fails_closed_at_snapshot(self):
        self.enter()
        self.mgr.advance({"SPY": D("49")}, at=at(1))
        # The book's own cash/fill invariant rejects tampering before
        # reconcile() could ever produce a misleading certificate.
        with sqlite3.connect(Path(self.tmp.name) / "book.sqlite") as conn:
            conn.execute("UPDATE book_meta SET value='1' WHERE key='cash'")
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.recon()

    def test_reserve_discrepancy_is_fatal_under_low_decimal_precision(self):
        from dataclasses import replace

        # A legitimate book-only hold explains all $500 of its reservation.
        # An additional venue reserve of two cents is therefore unexplained.
        self.book.reserve_buy(KEY, self.account(),
                              BuyProposal("SPY", D("10"), D("50"), D("48")),
                              reconciled=True)
        before = self.book.snapshot()
        self.assertEqual(before.reserved_cash, D("500"))
        venue = replace(self.venue.account_snapshot(), reserved_cash=D("0.02"),
                        available_cash=D("99999.98"))
        with patch.object(self.venue, "account_snapshot", return_value=venue):
            with localcontext() as ctx:
                ctx.prec = 2
                recon = self.recon()
                self.assertEqual(ctx.prec, 2)
        self.assertEqual(recon.status, "FATAL")
        self.assertIn("RESERVED_MISMATCH", kinds(recon))
        reopened = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                       session_id=before.session_id,
                                       storage_mode="reopen")
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertEqual(reopened.snapshot().cash, before.cash)
            self.assertEqual(reopened.snapshot().pending, before.pending)
        finally:
            reopened.close()

    def test_unsettled_fill_reconciliation_is_precision_independent(self):
        self.enter()
        self.venue.advance({"SPY": D("49.01")}, at=at(1))
        expected = self.recon()
        self.assertEqual(expected.status, "WARN")
        with localcontext() as ctx:
            ctx.prec = 2
            actual = self.recon()
            self.assertEqual(ctx.prec, 2)
        self.assertEqual(actual, expected)
        self.assertNotIn("CASH_MISMATCH", kinds(actual))
        self.mgr.sync(now=at(2))
        self.assertEqual(self.recon().status, "CLEAN")

    def test_session_mismatch_and_input_validation(self):
        with self.assertRaisesRegex(ValueError, "INVALID_RECONCILE_INPUT"):
            reconcile(self.book, self.ledger, self.venue,
                      at=datetime(2026, 11, 2))
        with self.assertRaisesRegex(ValueError, "INVALID_RECONCILE_INPUT"):
            reconcile(self.book, self.ledger, self.venue, at=at(),
                      cash_epsilon=D("-1"))
        other = OrderLedger(Path(self.tmp.name) / "o2.sqlite",
                            session_id="2026-11-03")
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_MISMATCH"):
                reconcile(self.book, other, self.venue, at=at())
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
