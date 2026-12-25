"""Hard-death containment for synthetic reduce-only SELLs, not durable venue recovery."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import DEFAULT, patch

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan, ExitPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
BUY = "a" * 64
SELL = "b" * 64

CHILD = """
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan, ExitPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

bp, lp, session, buy, sell, cut = sys.argv[1:]
now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
book = OfflineReservations(bp, session_id=session)
ledger = OrderLedger(lp, session_id=session)
venue = PaperBrokerAdapter()
manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
entry = EntryPlan(True, "PAPER_BUY_ALLOWED",
                  BuyProposal("SPY", D("100"), D("50"), D("48")), buy)
manager.execute_entry(entry, account, recon=reconcile(book, ledger, venue, at=now),
                      now=now, reconciled=True)
manager.advance({"SPY": D("49")}, at=now + timedelta(seconds=1))
now += timedelta(seconds=2)
clean = reconcile(book, ledger, venue, at=now)
if clean.status != "CLEAN" or ledger.get(buy).status != "FILLED":
    os._exit(74)
original = venue.dispatch

def cut_dispatch(request, *, client_order_id):
    order = ledger.get(sell)
    if (client_order_id != sell or request.side != "SELL"
            or request.qty != 60 or order.status != "SENT"
            or order.broker_order_id is not None):
        os._exit(75)
    snap = book.snapshot()
    if (snap.cash != D("95100") or snap.reserved_cash != D(0)
            or snap.positions != (("SPY", 100, D("4900")),)
            or venue.order_by_client(sell) is not None):
        os._exit(76)
    if cut == "after_accept":
        ack = original(request, client_order_id=client_order_id)
        accepted = venue.order_by_client(sell)
        if (not ack.accepted or accepted is None or accepted.qty != 60
                or accepted.status != "ACCEPTED" or ledger.get(sell).status != "SENT"):
            os._exit(77)
    elif cut != "before_accept":
        os._exit(78)
    # Hard process exit: no cleanup and no surviving in-memory venue.
    os._exit(73)

venue.dispatch = cut_dispatch
plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT", D("60"), sell, "SPY")
manager.execute_exit(plan, symbol="SPY", limit_price=D("50"), recon=clean, now=now)
os._exit(80)
"""


class SellDispatchProcessDeathTests(unittest.TestCase):
    def _exercise_cut(self, cut):
        with tempfile.TemporaryDirectory() as directory:
            bp = Path(directory) / "book.sqlite"
            lp = Path(directory) / "orders.sqlite"
            book = OfflineReservations(bp, session_id=SESSION)
            ledger = OrderLedger(lp, session_id=SESSION)
            try:
                # Intentionally cache a genuine but pre-trade CLEAN result.
                cached = reconcile(book, ledger, PaperBrokerAdapter(), at=NOW)
                self.assertEqual(cached.status, "CLEAN")
            finally:
                book.close()
                ledger.close()

            child = subprocess.run(
                [sys.executable, "-c", CHILD, str(bp), str(lp), SESSION, BUY, SELL, cut],
                capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
            db = sqlite3.connect(bp, timeout=1)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ROLLBACK")
            finally:
                db.close()

            baseline = None
            fatal_certificate = None
            now = NOW + timedelta(seconds=3)
            for reopening in range(2):
                book = OfflineReservations(bp, session_id=SESSION)
                ledger = OrderLedger(lp, session_id=SESSION)
                try:
                    venue = PaperBrokerAdapter()
                    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                    snap = book.snapshot()
                    self.assertEqual(snap.cash, D("95100"))
                    self.assertEqual(snap.reserved_cash, D(0))
                    self.assertEqual(snap.positions, (("SPY", 100, D("4900")),))
                    self.assertEqual(ledger.get(BUY).status, "FILLED")
                    self.assertEqual(sum(f.qty for f in ledger.fills(BUY)), 100)
                    view = ledger.get(SELL)
                    self.assertEqual((view.side, view.status, view.qty, view.filled),
                                     ("SELL", "SENT", 60, 0))
                    self.assertIsNone(view.broker_order_id)
                    self.assertEqual(ledger.fills(SELL), ())
                    before = (snap, ledger.orders(), ledger.fills(BUY), ledger.fills(SELL))
                    if reopening == 0:
                        self.assertFalse(snap.halted)
                        self.assertEqual(book._guard_state()[0], "CLEAR")
                        baseline = before
                    else:
                        self.assertEqual(book._guard_state()[0], "FATAL")
                        self.assertEqual(before, (replace(baseline[0], halted=True),
                                                  *baseline[1:]))
                    self.assertIn(f"UNRESOLVED_DISPATCH:{SELL}", manager.sync(now=now))
                    if reopening == 0:
                        fatal_certificate = reconcile(book, ledger, venue, at=now)
                        self.assertEqual(fatal_certificate.status, "FATAL")
                        self.assertTrue({"LOST_ACK", "POSITION_MISMATCH", "CASH_MISMATCH"}
                                        <= {d.kind for d in fatal_certificate.diffs})
                    else:
                        # Restart must retain FATAL and refuse before venue reads.
                        with patch.multiple(
                                venue, account_snapshot=DEFAULT, positions=DEFAULT,
                                open_orders=DEFAULT, order_status=DEFAULT,
                                order_by_client=DEFAULT, fills=DEFAULT) as reads:
                            with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                                reconcile(book, ledger, venue, at=now)
                            for read in reads.values():
                                read.assert_not_called()
                    fresh = fatal_certificate
                    self.assertEqual(book._guard_state()[0], "FATAL")
                    self.assertEqual(book.snapshot(), replace(baseline[0], halted=True))
                    with patch.object(venue, "dispatch",
                                      side_effect=AssertionError("redispatch")) as dispatch, \
                            patch.object(venue, "cancel",
                                         side_effect=AssertionError("unexpected cancel")) as cancel:
                        for key in (SELL, "c" * 64):
                            plan = ExitPlan("PROPOSE_PAPER_SELL", "TAKE_PROFIT",
                                            D("60"), key, "SPY")
                            with self.assertRaisesRegex(ValueError, "^UNRESOLVED_DISPATCH$"):
                                manager.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                                                     recon=cached, now=now)
                            with self.assertRaisesRegex(ValueError, "^STALE_OR_UNCLEAN_RECONCILIATION$"):
                                manager.execute_exit(plan, symbol="SPY", limit_price=D("50"),
                                                     recon=fresh, now=now)
                        entry = EntryPlan(True, "PAPER_BUY_ALLOWED",
                                          BuyProposal("QQQ", D("100"), D("50"), D("48")), "d" * 64)
                        account = PaperAccount(D("100000"), D("100000"), snap.cash, D(0), SESSION)
                        with self.assertRaisesRegex(ValueError, "^UNRESOLVED_DISPATCH$"):
                            manager.execute_entry(entry, account, recon=cached,
                                                  now=now, reconciled=True)
                        with self.assertRaisesRegex(ValueError, "^UNRESOLVED_DISPATCH$"):
                            manager.cancel(SELL, now=now)
                        dispatch.assert_not_called()
                        cancel.assert_not_called()
                    self.assertEqual(venue.open_orders(), ())
                    self.assertEqual(venue.positions(), ())
                    self.assertEqual((book.snapshot(), ledger.orders(), ledger.fills(BUY),
                                      ledger.fills(SELL)),
                                     (replace(baseline[0], halted=True), *baseline[1:]))
                    self.assertEqual(book._guard_state()[0], "FATAL")
                finally:
                    book.close()
                    ledger.close()

    def test_sell_death_after_sent_before_local_acceptance(self):
        self._exercise_cut("before_accept")

    def test_sell_death_after_local_acceptance_before_ack(self):
        self._exercise_cut("after_accept")


if __name__ == "__main__":
    unittest.main()
