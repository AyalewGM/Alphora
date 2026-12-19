"""Hard process death inside the local dispatch fence, synthetic only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
KEY = "a" * 64

CHILD = """
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal as D
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

bp, lp, session, key, cut = sys.argv[1:]
now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
book = OfflineReservations(bp, session_id=session)
ledger = OrderLedger(lp, session_id=session)
venue = PaperBrokerAdapter()
manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
original = venue.dispatch

def cut_dispatch(request, *, client_order_id):
    if client_order_id != key or ledger.get(key).status != "SENT":
        os._exit(74)
    if book.snapshot().reserved_cash != D("5000"):
        os._exit(75)
    if venue.order_by_client(key) is not None:
        os._exit(76)
    if cut == "after_accept":
        ack = original(request, client_order_id=client_order_id)
        if not ack.accepted or venue.order_by_client(key) is None:
            os._exit(77)
        if ledger.get(key).status != "SENT":
            os._exit(78)
    elif cut != "before_accept":
        os._exit(79)
    # No cleanup: abandon the writer lock and process-local venue.
    os._exit(73)

venue.dispatch = cut_dispatch
plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                 BuyProposal("SPY", D("100"), D("50"), D("48")), key)
account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
manager.execute_entry(plan, account, recon=reconcile(book, ledger, venue, at=now),
                      now=now, reconciled=True)
os._exit(80)
"""


class DispatchProcessDeathTests(unittest.TestCase):
    def _exercise_cut(self, cut):
        with tempfile.TemporaryDirectory() as directory:
            bp = Path(directory) / "book.sqlite"
            lp = Path(directory) / "orders.sqlite"
            book = OfflineReservations(bp, session_id=SESSION)
            ledger = OrderLedger(lp, session_id=SESSION)
            try:
                cached = reconcile(book, ledger, PaperBrokerAdapter(), at=NOW)
                self.assertEqual(cached.status, "CLEAN")
            finally:
                book.close()
                ledger.close()
            child = subprocess.run(
                [sys.executable, "-c", CHILD, str(bp), str(lp), SESSION, KEY, cut],
                capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(child.returncode, 73, child.stdout + child.stderr)

            # The abandoned writer lock must be available after hard death.
            db = sqlite3.connect(bp, timeout=1)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ROLLBACK")
            finally:
                db.close()

            baseline = None
            now = NOW + timedelta(seconds=1)
            for _ in range(2):
                book = OfflineReservations(bp, session_id=SESSION)
                ledger = OrderLedger(lp, session_id=SESSION)
                try:
                    venue = PaperBrokerAdapter()
                    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                    view = ledger.get(KEY)
                    snap = book.snapshot()
                    self.assertEqual(view.status, "SENT")
                    self.assertIsNone(view.broker_order_id)
                    self.assertEqual(snap.cash, D("100000"))
                    self.assertEqual(snap.reserved_cash, D("5000"))
                    self.assertEqual(snap.positions, ())
                    before = (snap, ledger.orders(), ledger.fills(KEY))
                    if baseline is None:
                        baseline = before
                    self.assertEqual(before, baseline)
                    self.assertIn(f"UNRESOLVED_DISPATCH:{KEY}", manager.sync(now=now))
                    fresh = reconcile(book, ledger, venue, at=now)
                    self.assertIn("LOST_ACK", [d.kind for d in fresh.diffs])
                    for key, symbol in ((KEY, "SPY"), ("b" * 64, "QQQ")):
                        plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                                         BuyProposal(symbol, D("100"), D("50"), D("48")), key)
                        account = PaperAccount(D("100000"), D("100000"),
                                               snap.cash, D(0), SESSION)
                        with self.assertRaisesRegex(ValueError, "^UNRESOLVED_DISPATCH$"):
                            manager.execute_entry(plan, account, recon=cached,
                                                  now=now, reconciled=True)
                    with self.assertRaisesRegex(ValueError, "^UNRESOLVED_DISPATCH$"):
                        manager.cancel(KEY, now=now)
                    self.assertEqual(venue.open_orders(), ())
                    self.assertEqual(venue.positions(), ())
                    self.assertEqual((book.snapshot(), ledger.orders(), ledger.fills(KEY)),
                                     before)
                finally:
                    book.close()
                    ledger.close()

    def test_death_after_sent_before_local_acceptance(self):
        self._exercise_cut("before_accept")

    def test_death_after_local_acceptance_before_ack(self):
        self._exercise_cut("after_accept")


if __name__ == "__main__":
    unittest.main()
