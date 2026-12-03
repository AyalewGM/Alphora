"""Runner settlement refusals must retain a durable BUY veto (#42)."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 21, tzinfo=timezone.utc)


def session(price, *, entry=False):
    return SessionDay(
        SESSION, NOW, {"SPY": Bar(date(2026, 11, 2), *([D(price)] * 4), 1000)},
        {"SPY": SessionSignal("WATCHLIST", "VERIFIED")} if entry else {})


class RunnerSettlementGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "book.sqlite"
        self.book = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                                  session_id=SESSION)
        self.addCleanup(self.ledger.close)
        self.venue = PaperBrokerAdapter()

    def runner(self):
        return PaperSessionRunner(book=self.book, ledger=self.ledger,
                                  adapter=self.venue, take_profit_pct=D("100"))

    def assert_guarded_without_terminal_halt(self):
        with sqlite3.connect(self.path) as db:
            guard = db.execute("SELECT state FROM reconciliation_guard").fetchone()
            halt = db.execute("SELECT value FROM book_meta WHERE key='halted'").fetchone()
        self.assertEqual(guard, ("CHECKING",))
        self.assertEqual(halt, ("0",))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
            self.assertIsNone(reopened.begin_reconciliation())
        finally:
            reopened.close()

    def test_refused_advance_at_loss_boundary_retains_guard(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("90000"))
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        self.assertEqual(before.cash + D("40") * 200, D("98000"))
        orders = self.ledger.orders()
        runner = self.runner()

        def refuse(*args, **kwargs):
            self.assertTrue(self.book.reconciliation_guarded())
            raise RuntimeError("SYNTHETIC_ARCHIVE_REFUSAL")

        runner._mgr.advance = refuse
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_ARCHIVE_REFUSAL"):
            runner.run((session("40", entry=True),))
        self.assert_guarded_without_terminal_halt()
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        retry = self.runner().run((session("50", entry=True),))
        self.assertTrue(retry.halted)
        self.assertEqual(self.ledger.orders(), orders)

    def test_interrupted_final_advance_preserves_accepted_buy_for_settlement(self):
        runner = self.runner()
        original = runner._mgr.advance
        calls = 0

        def interrupt(marks, *, at):
            nonlocal calls
            calls += 1
            self.assertTrue(self.book.reconciliation_guarded())
            if calls == 3:
                raise SystemExit("synthetic interruption")
            return original(marks, at=at)

        runner._mgr.advance = interrupt
        with self.assertRaises(SystemExit):
            runner.run((session("50", entry=True),))
        self.assert_guarded_without_terminal_halt()
        order, = self.ledger.orders()
        self.assertEqual(order.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("10000"))
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), SESSION)
        proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.book.reserve_buy("new-buy", account, proposal, reconciled=True)
        # This is explicit supervised settlement of the already accepted
        # synthetic BUY; the durable guard must not reject its receipt.
        original({"SPY": D("50")}, at=NOW)
        self.assertEqual(self.ledger.get(order.client_order_id).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D("90000"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 200, D("10000")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assert_guarded_without_terminal_halt()


    def test_clean_settlement_persists_loss_before_releasing_guard(self):
        self.runner().run((session("50", entry=True),))
        runner = self.runner()
        original = self.book.finish_reconciliation
        calls = 0

        def interrupt(token, *, fatal):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.assertFalse(fatal)
                with sqlite3.connect(self.path) as db:
                    state = db.execute("SELECT state FROM reconciliation_guard").fetchone()
                    halted = db.execute("SELECT value FROM book_meta WHERE key='halted'").fetchone()
                self.assertEqual(state, ("CHECKING",))
                self.assertEqual(halted, ("1",))
                raise SystemExit("after loss before guard release")
            return original(token, fatal=fatal)

        self.book.finish_reconciliation = interrupt
        with self.assertRaises(SystemExit):
            runner.run((session("40", entry=True),))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            account = PaperAccount(D("98000"), D("100000"), D("90000"), D("-2000"), SESSION)
            proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.reserve_buy("blocked", account, proposal, reconciled=True)
        finally:
            reopened.close()

    def test_clean_settlement_loss_observer_failure_retains_guard(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        runner = self.runner()

        def refuse(account, *, reconciled=False):
            self.assertTrue(reconciled)
            self.assertTrue(self.book.reconciliation_guarded())
            self.assertEqual(account.equity, D("98000"))
            raise RuntimeError("SYNTHETIC_LOSS_OBSERVER_FAILURE")

        self.book.observe_daily_loss = refuse
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_LOSS_OBSERVER_FAILURE"):
            runner.run((session("40", entry=True),))
        self.assert_guarded_without_terminal_halt()
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
