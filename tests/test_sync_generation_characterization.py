"""Diagnostic characterization of mixed-generation sync on pinned #200.

These tests intentionally document the current conservative FATAL behavior,
not the desired common-owner contract. Do not merge this diagnostic as the
final regression. Replace mixed-generation expectations with bounded retry
or durable quarantine after the owner is implemented. All venue activity is
in-memory synthetic paper fixtures, with deterministic interposition.
"""
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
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


class SyncGenerationCharacterizationTests(unittest.TestCase):
    def _exercise(self, scenario):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            book_path = Path(tmp) / "book.sqlite"
            ledger_path = Path(tmp) / "orders.sqlite"

            def connections():
                book = OfflineReservations(book_path, session_id=SESSION)
                stack.callback(book.close)
                ledger = OrderLedger(ledger_path, session_id=SESSION)
                stack.callback(ledger.close)
                return book, ledger

            def guard():
                with closing(sqlite3.connect(book_path)) as db:
                    return db.execute(
                        "SELECT state FROM reconciliation_guard WHERE id=1"
                    ).fetchone()[0]

            def journal():
                with closing(sqlite3.connect(ledger_path)) as db:
                    return tuple(db.execute(
                        "SELECT sequence, canonical, record_hash "
                        "FROM order_events ORDER BY sequence"))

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
            ack = manager_a.execute_entry(
                plan, account, recon=clean, now=T0, reconciled=True)
            self.assertEqual(ack.status, "ACKED")
            self.assertEqual(guard(), "CLEAR")
            self.assertEqual(book_a.snapshot().reserved_cash, D("5000"))
            self.assertEqual(ledger_a.fills(KEY), ())
            later = T0 + timedelta(seconds=1)
            observed = []

            def capture_settled():
                self.assertEqual(ledger_b.get(KEY).status, "FILLED")
                self.assertEqual(venue.order_status(ack.broker_order_id).status,
                                 "FILLED")
                self.assertEqual(len(ledger_b.fills(KEY)), 1)
                self.assertEqual(guard(), "CLEAR")
                observed.append((ledger_b.get(KEY), book_b.snapshot(),
                                 ledger_b.fills(KEY), journal()))

            if scenario == "venue":
                original = venue.fills
                entered = False

                def advance_between_reads(broker_id):
                    nonlocal entered
                    if not entered:
                        entered = True
                        self.assertEqual(venue.order_status(broker_id).filled, 0)
                        self.assertEqual(len(manager_b.advance(
                            {"SPY": D("49")}, at=later)), 1)
                        capture_settled()
                    return original(broker_id)

                with patch.object(venue, "fills", side_effect=advance_between_reads):
                    with self.assertRaisesRegex(RuntimeError,
                                                "^SYNC_RECEIPT_DIVERGENCE$"):
                        manager_a.sync(now=later)
            else:
                self.assertEqual(len(venue.advance({"SPY": D("49")},
                                                   at=later)), 1)
                if scenario == "ledger":
                    original = OrderLedger.fills
                    entered = False

                    def settle_between_reads(ledger, client_id):
                        nonlocal entered
                        if ledger is ledger_a and not entered:
                            entered = True
                            self.assertEqual(ledger_a.get(KEY).filled, 0)
                            self.assertEqual(venue.order_status(
                                ack.broker_order_id).filled, 100)
                            manager_b.sync(now=later)
                            capture_settled()
                        return original(ledger, client_id)

                    with patch.object(OrderLedger, "fills",
                                      new=settle_between_reads):
                        with self.assertRaisesRegex(RuntimeError,
                                                    "^SYNC_RECEIPT_DIVERGENCE$"):
                            manager_a.sync(now=later)
                elif scenario in ("corrupt_identity", "corrupt_quantity"):
                    original = venue.fills
                    before = (ledger_a.get(KEY), book_a.snapshot(), journal())

                    def corrupt(broker_id):
                        receipts = original(broker_id)
                        self.assertEqual(len(receipts), 1)
                        change = ({"client_order_id": "b" * 64}
                                  if scenario == "corrupt_identity" else {"qty": 99})
                        return (replace(receipts[0], **change),)

                    with patch.object(venue, "fills", side_effect=corrupt):
                        with self.assertRaisesRegex(RuntimeError,
                                                    "^SYNC_RECEIPT_DIVERGENCE$"):
                            manager_a.sync(now=later)
                    self.assertEqual(guard(), "FATAL")
                    self.assertEqual((ledger_a.get(KEY), book_a.snapshot(),
                                      journal()), (before[0],
                                      replace(before[1], halted=True), before[2]))
                    self.assertEqual(ledger_a.fills(KEY), ())
                    self.assertEqual(book_a.snapshot().reserved_cash, D("5000"))
                    # Genuine receipts remain recoverable; a FATAL latch
                    # must not authorize new exposure or erase accepted fills.
                    manager_b.sync(now=later)
                else:
                    self.assertEqual(scenario, "stable")
                    manager_a.sync(now=later)
                    capture_settled()

            if scenario in ("venue", "ledger"):
                self.assertEqual(len(observed), 1)
                self.assertEqual((ledger_a.get(KEY), book_a.snapshot(),
                                  ledger_a.fills(KEY), journal()), (
                                  observed[0][0], replace(observed[0][1], halted=True),
                                  observed[0][2], observed[0][3]))
            expected_guard = "CLEAR" if scenario == "stable" else "FATAL"
            self.assertEqual(guard(), expected_guard)
            self.assertEqual(ledger_a.get(KEY).status, "FILLED")
            snapshot = book_a.snapshot()
            self.assertEqual(snapshot.halted, scenario != "stable")
            self.assertEqual(snapshot.cash, D("95100"))
            self.assertEqual(snapshot.reserved_cash, D(0))
            self.assertEqual(snapshot.positions, (("SPY", 100, D("4900")),))
            self.assertEqual(len(ledger_a.fills(KEY)), 1)
            before_replay = (ledger_a.get(KEY), snapshot, ledger_a.fills(KEY),
                             journal())
            book_c, ledger_c = connections()
            PaperOrderManager(book=book_c, ledger=ledger_c,
                              adapter=venue).sync(now=later + timedelta(seconds=1))
            self.assertEqual((ledger_c.get(KEY), book_c.snapshot(),
                              ledger_c.fills(KEY), journal()), before_replay)
            self.assertEqual(guard(), expected_guard)

    def test_stable_generation_settles_without_fatal(self):
        self._exercise("stable")

    def test_venue_mixed_generation_currently_latches_fatal(self):
        self._exercise("venue")

    def test_ledger_mixed_generation_currently_latches_fatal(self):
        self._exercise("ledger")

    def test_corrupt_identity_latches_fatal_and_preserves_hold(self):
        self._exercise("corrupt_identity")

    def test_corrupt_quantity_latches_fatal_and_preserves_hold(self):
        self._exercise("corrupt_quantity")


if __name__ == "__main__":
    unittest.main()
