"""Deterministic manager-level regression for a delayed local paper ACK.

Two independent book/ledger connections share the existing in-memory synthetic
venue. The scheduling hook runs after dispatch and release of the book writer,
but before the original manager persists the positive ACK. No threads, external
services, live adapters or credentials are needed.
"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


SESSION = "2026-11-02"
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
KEY = "a" * 64


class ManagerLateAckBoundaryTests(unittest.TestCase):
    def _exercise(self, outcome):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            book_path = root / "book.sqlite"
            ledger_path = root / "orders.sqlite"

            def connections():
                book = OfflineReservations(book_path, session_id=SESSION)
                stack.callback(book.close)
                ledger = OrderLedger(ledger_path, session_id=SESSION)
                stack.callback(ledger.close)
                return book, ledger

            def journal():
                with closing(sqlite3.connect(ledger_path)) as db:
                    return tuple(db.execute(
                        "SELECT sequence, canonical, record_hash FROM "
                        "order_events ORDER BY sequence"))

            book_a, ledger_a = connections()
            book_b, ledger_b = connections()
            venue = PaperBrokerAdapter()
            manager_a = PaperOrderManager(book=book_a, ledger=ledger_a,
                                          adapter=venue)
            manager_b = PaperOrderManager(book=book_b, ledger=ledger_b,
                                          adapter=venue)
            account = PaperAccount(D("100000"), D("100000"),
                                   book_a.snapshot().cash, D("0"), SESSION)
            plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                             BuyProposal("SPY", D("100"), D("50"), D("48")),
                             KEY)
            clean = reconcile(book_a, ledger_a, venue, at=T0)
            self.assertEqual(clean.status, "CLEAN")
            original = OrderLedger.mark_acked
            observed = []

            def delayed_ack(ledger, client_id, broker_id, *, now):
                if ledger is ledger_a:
                    self.assertFalse(observed)
                    self.assertEqual(ledger_b.get(KEY).status, "SENT")
                    self.assertEqual(book_b.snapshot().reserved_cash, D("5000"))
                    later = T0 + timedelta(seconds=1)
                    if outcome == "FILLED":
                        self.assertEqual(len(manager_b.advance(
                            {"SPY": D("49")}, at=later)), 1)
                    elif outcome == "CANCELLED":
                        manager_b.sync(now=later)
                        manager_b.cancel(KEY, now=later + timedelta(seconds=1))
                    else:
                        manager_b.expire_session(at=later)
                    advanced = ledger_b.get(KEY)
                    self.assertEqual(advanced.status, outcome)
                    observed.append((advanced, book_b.snapshot(),
                                     ledger_b.fills(KEY), journal()))
                return original(ledger, client_id, broker_id, now=now)

            with patch.object(OrderLedger, "mark_acked", new=delayed_ack):
                result = manager_a.execute_entry(
                    plan, account, recon=clean, now=T0, reconciled=True)

            self.assertEqual(len(observed), 1)
            advanced, snapshot, fills, events = observed[0]
            self.assertEqual(result, advanced)
            self.assertEqual(ledger_a.get(KEY), advanced)
            self.assertEqual(book_a.snapshot(), snapshot)
            self.assertEqual(ledger_a.fills(KEY), fills)
            self.assertEqual(journal(), events)
            self.assertEqual(sum(json.loads(row[1])["kind"] == "ACKED"
                                 for row in events), 1)
            self.assertEqual(snapshot.reserved_cash, D(0))
            if outcome == "FILLED":
                self.assertEqual(snapshot.cash, D("95100"))
                self.assertEqual(snapshot.positions, (("SPY", 100, D("4900")),))
                self.assertEqual(len(fills), 1)
            else:
                self.assertEqual(snapshot.cash, D("100000"))
                self.assertEqual(snapshot.positions, ())
                self.assertEqual(fills, ())

            # Reopen both durable stores; the synthetic venue is deliberately
            # retained, so this is not a cold venue/process recovery test.
            reopened_book, reopened_ledger = connections()
            reopened = PaperOrderManager(book=reopened_book,
                                         ledger=reopened_ledger, adapter=venue)
            reopened.sync(now=T0 + timedelta(seconds=4))
            self.assertEqual(reopened_ledger.get(KEY), advanced)
            self.assertEqual(reopened_book.snapshot(), snapshot)
            self.assertEqual(reopened_ledger.fills(KEY), fills)
            self.assertEqual(journal(), events)

    def test_late_positive_ack_after_other_manager_full_fill(self):
        self._exercise("FILLED")

    def test_late_positive_ack_after_other_manager_cancel(self):
        self._exercise("CANCELLED")

    def test_late_positive_ack_after_other_manager_expiry(self):
        self._exercise("EXPIRED")


if __name__ == "__main__":
    unittest.main()
