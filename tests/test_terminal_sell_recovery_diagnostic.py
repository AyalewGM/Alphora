"""Characterize the legacy manager's terminal SELL accounting gap.

Diagnostic only: passing the fault case demonstrates an unresolved defect,
not accepted settlement behavior. Disposable stores and in-memory local venue;
book/ledger reopen is NOT a cold venue restart. No network or broker access.
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan, ExitPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
BUY = "a" * 64
SELL = "b" * 64


def at(seconds=0):
    return T0 + timedelta(seconds=seconds)


class TerminalSellRecoveryDiagnostic(unittest.TestCase):
    def _exercise(self, halted, fault):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venue = PaperBrokerAdapter()
            book = OfflineReservations(root / "book.sqlite", session_id=SESSION)
            ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
            try:
                manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                account = PaperAccount(D("100000"), D("100000"),
                                       book.snapshot().cash, D("0"), SESSION)
                entry = EntryPlan(True, "PAPER_BUY_ALLOWED",
                                  BuyProposal("SPY", D("100"), D("50"), D("48")), BUY)
                manager.execute_entry(entry, account,
                                      recon=reconcile(book, ledger, venue, at=at()),
                                      now=at(), reconciled=True)
                manager.advance({"SPY": D("49")}, at=at(1))
                if halted:
                    book.halt()
                exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT",
                                     D("40"), SELL, "SPY")
                accepted = manager.execute_exit(
                    exit_plan, symbol="SPY", limit_price=D("48"),
                    recon=reconcile(book, ledger, venue, at=at(2)), now=at(2))
                self.assertEqual(accepted.status, "ACKED")
                before = book.snapshot()
                self.assertEqual(before.cash, D("95100"))
                self.assertEqual(before.positions, (("SPY", 100, D("4900")),))
                self.assertEqual(before.halted, halted)
                if fault:
                    with patch.object(OfflineReservations, "record_hypothetical_sell",
                                      side_effect=RuntimeError("INJECTED_SELL_BOOK_FAILURE")):
                        with self.assertRaisesRegex(RuntimeError, "INJECTED_SELL_BOOK_FAILURE"):
                            manager.advance({"SPY": D("48")}, at=at(3))
                else:
                    manager.advance({"SPY": D("48")}, at=at(3))
                done = ledger.get(SELL)
                self.assertEqual((done.status, done.filled), ("FILLED", 40))
                receipts = ledger.fills(SELL)
                self.assertEqual(len(receipts), 1)
                self.assertEqual(venue.account_snapshot().cash, D("97020"))
                self.assertEqual(venue.positions()[0].qty, 60)
                if fault:
                    self.assertEqual(book.snapshot(), before)
                else:
                    self.assertEqual(book.snapshot().cash, D("97020"))
                    self.assertEqual(book.snapshot().positions, (("SPY", 60, D("2940")),))
                # Reopen both actual persistent stores, retaining the same
                # asserted local venue as the existing manager BUY recovery test.
                book.close()
                ledger.close()
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION)
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                for second in (4, 5):
                    self.assertEqual(manager.sync(now=at(second)), ())
                    self.assertEqual(ledger.get(SELL), done)
                    self.assertEqual(ledger.fills(SELL), receipts)
                    after = book.snapshot()
                    self.assertEqual(after.halted, halted)
                    if fault:
                        # Known bad behavior. Replace this assertion with exact
                        # atomic rollback or recovered accounting on a fix branch.
                        self.assertEqual(after, before)
                        self.assertNotEqual(after.cash, venue.account_snapshot().cash)
                    else:
                        self.assertEqual(after.cash, D("97020"))
                        self.assertEqual(after.positions, (("SPY", 60, D("2940")),))
            finally:
                book.close()
                ledger.close()

    def test_healthy_terminal_sell_settles_exactly_once(self):
        for halted in (False, True):
            with self.subTest(halted=halted):
                self._exercise(halted, fault=False)

    def test_diagnostic_terminal_sell_book_failure_survives_reopen(self):
        for halted in (False, True):
            with self.subTest(halted=halted):
                self._exercise(halted, fault=True)
