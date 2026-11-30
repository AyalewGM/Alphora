"""Real subprocess exit at the asserted refusal/release boundary.

The dispatch ACK is deliberately a synthetic local assertion, not durable
venue evidence. These regressions prove conservative book/ledger persistence
only; they do not enable recovery or certify cross-store atomic settlement.
"""
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations


_SESSION = "2026-11-02"
_KEY = "a" * 64
_NOW = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
_CHILD = r"""
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch
from alphora.broker.base import DispatchAck
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

root, cut = Path(sys.argv[1]), sys.argv[2]
session = "2026-11-02"
key = "a" * 64
now = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
book = OfflineReservations(root / "book.sqlite", session_id=session)
ledger = OrderLedger(root / "orders.sqlite", session_id=session)
venue = PaperBrokerAdapter()
manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                 BuyProposal("SPY", D("100"), D("50"), D("48")), key)
release = book.cancel_remaining

def stop_at_release(intent_id, **kwargs):
    # Ensure the exit actually occurs at the intended boundary.
    assert intent_id == key
    receipt = ledger.dispatch_refusal_receipt(key)
    assert receipt is not None and receipt.status == "REJECTED"
    assert book.snapshot().reserved_cash == D("5000")
    if cut == "after":
        release(intent_id, **kwargs)
        assert book.snapshot().reserved_cash == D(0)
    os._exit(77)

with patch.object(venue, "dispatch",
                  return_value=DispatchAck(key, None, False, "INSUFFICIENT_CASH")), \
        patch.object(book, "cancel_remaining", side_effect=stop_at_release):
    manager.execute_entry(plan, account, recon=reconcile(book, ledger, venue, at=now),
                          now=now, reconciled=True)
raise AssertionError("expected process exit not reached")
"""


class DispatchRefusalProcessDeathTests(unittest.TestCase):
    def test_refusal_release_cut_preserves_exact_cash_and_terminal_state(self):
        for cut, expected_hold in (("before", D("5000")), ("after", D(0))):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = subprocess.run(
                    [sys.executable, "-c", _CHILD, str(root), cut],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
                # Fresh connections and a fresh, empty simulator on each
                # restart; absence must not authorize a stranded release.
                for attempt in range(2):
                    book = OfflineReservations(root / "book.sqlite", session_id=_SESSION)
                    ledger = OrderLedger(root / "orders.sqlite", session_id=_SESSION)
                    try:
                        venue = PaperBrokerAdapter()
                        manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                        order = ledger.get(_KEY)
                        self.assertEqual((order.status, order.filled), ("REJECTED", 0))
                        self.assertIsNone(order.broker_order_id)
                        self.assertEqual(ledger.dispatch_refusal_receipt(_KEY), order)
                        self.assertEqual(ledger.fills(_KEY), ())
                        for snapshot in (book.snapshot(),):
                            self.assertEqual(snapshot.cash, D("100000"))
                            self.assertEqual(snapshot.reserved_cash, expected_hold)
                            self.assertEqual(snapshot.positions, ())
                        manager.sync(now=_NOW + timedelta(seconds=attempt + 1))
                        self.assertEqual(book.snapshot().cash, D("100000"))
                        self.assertEqual(book.snapshot().reserved_cash, expected_hold)
                        self.assertEqual(book.snapshot().positions, ())
                        self.assertEqual(ledger.get(_KEY), order)
                        self.assertEqual(ledger.dispatch_refusal_receipt(_KEY), order)
                        self.assertEqual(venue.open_orders(), ())
                    finally:
                        ledger.close()
                        book.close()
