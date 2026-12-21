"""Process-death diagnostic for accepted, unsettled paper receipts.

Only an in-memory paper venue and asserted synthetic partial receipts are
used. The child dies before the exception handler can publish FATAL.
A fresh empty venue cannot authorize settlement; containment is not recovery.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora.broker.base import FillEvent
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
KEY = "a" * 64
FRESH_KEY = "b" * 64
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)


def at(seconds=0):
    return T0 + timedelta(seconds=seconds)


def plan(key):
    return EntryPlan(True, "PAPER_BUY_ALLOWED",
                     BuyProposal("SPY", D("100"), D("50"), D("48")), key)


def account(cash):
    return PaperAccount(D("100000"), D("100000"), cash, D("0"), SESSION)


def crash_during_book_write(root, status):
    book = OfflineReservations(root / "book.sqlite", session_id=SESSION)
    ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
    venue = PaperBrokerAdapter()
    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
    manager.execute_entry(plan(KEY), account(D("100000")), fee_budget=D("10"),
                          recon=reconcile(book, ledger, venue, at=at()),
                          now=at(), reconciled=True)
    order = venue.order_by_client(KEY)
    prior = FillEvent("test-partial", order.broker_order_id, KEY, "SPY", "BUY",
                      40, D("49"), D("2"), at(1))
    ledger.record_fill(KEY, prior.fill_id, prior.qty, prior.price,
                       fee=prior.fee, occurred_at=prior.occurred_at, now=at(1))
    book.record_hypothetical_fill(KEY, prior.fill_id, prior.qty, prior.price,
                                  fee=prior.fee)
    fresh = FillEvent("mixed-terminal-interrupted", order.broker_order_id,
                      KEY, "SPY", "BUY", 20, D("49"), D("1"), at(2))
    terminal = replace(order, status=status, filled=60, avg_fill_price=D("49"))
    original = book._record_buy_fill_locked

    def die_after_write(intent_id, fill_id, *args, **kwargs):
        result = original(intent_id, fill_id, *args, **kwargs)
        if fill_id == fresh.fill_id:
            # Accepted receipt must already be durable; no Python cleanup,
            # rollback handler or FATAL publication is allowed to run.
            assert ledger.get(KEY).filled == 60
            os._exit(73)
        return result

    with patch.object(venue, "order_status", return_value=terminal), \
            patch.object(venue, "order_by_client", return_value=terminal), \
            patch.object(venue, "fills", return_value=(prior, fresh)), \
            patch.object(venue, "dispatch", side_effect=AssertionError("redispatch")), \
            patch.object(book, "_record_buy_fill_locked", side_effect=die_after_write):
        manager.sync(now=at(3))
    raise AssertionError("crash point not reached")


class TerminalProcessDeathTests(unittest.TestCase):
    def test_cold_empty_venue_retains_accepted_obligations_and_vetoes_admission(self):
        for status in ("CANCELLED", "EXPIRED"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                child = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--crash", tmp, status],
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    before = book.snapshot()
                    self.assertEqual(before.cash, D("98038"))
                    self.assertEqual(before.reserved_cash, D("3008"))
                    self.assertEqual(before.positions, (("SPY", 40, D("1962")),))
                    accepted = ledger.fills(KEY)
                    self.assertEqual(ledger.get(KEY).filled, 60)
                    self.assertEqual({f.fill_id: (f.qty, f.price, f.fee) for f in accepted},
                                     {"test-partial": (40, D("49"), D("2")),
                                      "mixed-terminal-interrupted": (20, D("49"), D("1"))})
                    venue = PaperBrokerAdapter()
                    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                    with patch.object(venue, "dispatch",
                                      side_effect=AssertionError("unexpected dispatch")) as dispatch:
                        cert = reconcile(book, ledger, venue, at=at(4))
                        self.assertEqual(cert.status, "FATAL")
                        with self.assertRaisesRegex(ValueError, "STALE_OR_UNCLEAN_RECONCILIATION"):
                            manager.execute_entry(plan(FRESH_KEY), account(before.cash),
                                                  recon=cert, now=at(4), reconciled=True)
                        with self.assertRaisesRegex(RuntimeError, "VENUE_ORDER_MISSING"):
                            manager.sync(now=at(5))
                        dispatch.assert_not_called()
                    self.assertIsNone(ledger.get(FRESH_KEY))
                    self.assertEqual(ledger.fills(KEY), accepted)
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                    self.assertEqual(book._guard_state()[0], "FATAL")
                finally:
                    book.close()
                    ledger.close()
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                    self.assertEqual(book._guard_state()[0], "FATAL")
                    self.assertEqual(ledger.fills(KEY), accepted)
                    self.assertIsNone(ledger.get(FRESH_KEY))
                finally:
                    book.close()
                    ledger.close()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--crash":
        crash_during_book_write(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
