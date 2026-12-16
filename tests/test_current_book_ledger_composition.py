"""Disconnected composition fixture on current lineage, not runtime ownership.

Reuse the existing checked book/ledger operations. The explicit private
connection reassignment is a test fixture ONLY; no migration, venue or
dispatch authority is established.
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class CurrentBookLedgerCompositionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "common.sqlite"
        self.session = "2026-11-02"
        self.now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        self.oid = "a" * 64
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        # Seed only local synthetic records, before the shared owner.
        try:
            account = PaperAccount(D(100000), D(100000), D(100000),
                                   D(0), self.session)
            self.book.reserve_buy(self.oid, account,
                                  BuyProposal("SPY", D(100), D(50), D(48)),
                                  fee_budget=D(1), reconciled=True)
            self.ledger.create(self.oid, symbol="SPY", side="BUY", qty=100,
                               limit_price=D(50), stop_price=D(48), now=self.now)
            self.ledger.mark_sent(self.oid, now=self.now)
            self.ledger.mark_acked(self.oid, "synthetic-ack", now=self.now)
        finally:
            self.ledger.close()
        self.ledger._db = self.book._db

    def owner(self):
        return _scoped_financial_write(
            self.book._db,
            {"book": self.book._transaction_rows,
             "ledger": self.ledger._transaction_rows},
            {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                      "hypothetical_sells", "reconciliation_guard"),
             "ledger": ("orders", "order_events", "order_fills", "ledger_meta")})

    def rows(self):
        return tuple(self.book._db.iterdump())

    def post(self, tx, fill_id, qty, price, fee, seconds):
        stamp = self.now + timedelta(seconds=seconds)
        order = tx.apply("ledger", self.ledger._record_fill_locked,
                         self.oid, fill_id, qty, price, fee=fee,
                         occurred_at=stamp, now=stamp)
        book = tx.apply("book", self.book._record_checked_buy_fill_locked,
                        self.oid, fill_id, qty, price, fee=fee,
                        expected_order=("SPY", 100, D(50), D(48)))
        return order, book

    def test_partial_full_exact_replay_and_reopen(self):
        with self.owner() as tx:
            order, book = self.post(tx, "f1", 40, D(49), D("0.40"), 1)
            self.assertEqual((order.status, order.filled),
                             ("PARTIALLY_FILLED", 40))
            self.assertEqual(book.cash, D("98039.60"))
            self.assertEqual(book.reserved_cash, D("3000.60"))
        before = self.rows()
        with self.owner() as tx:
            self.assertEqual(self.post(tx, "f1", 40, D(49), D("0.40"), 1),
                             (order, book))
        self.assertEqual(self.rows(), before)
        with self.owner() as tx:
            order, book = self.post(tx, "f2", 60, D(50), D("0.60"), 2)
            self.assertEqual((order.status, order.filled), ("FILLED", 100))
            self.assertEqual(book.cash, D(95039))
            self.assertEqual(book.reserved_cash, D(0))
            self.assertEqual(book.positions, (("SPY", 100, D(4961)),))
        other_book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(other_book.close)
        other_ledger = OrderLedger(self.path, session_id=self.session)
        self.addCleanup(other_ledger.close)
        self.assertEqual(other_book.snapshot(), book)
        self.assertEqual(other_ledger.get(self.oid), order)

    def test_book_failure_rolls_back_provisional_ledger_fill(self):
        before = self.rows()
        with self.assertRaises(ValueError):
            with self.owner() as tx:
                stamp = self.now + timedelta(seconds=1)
                order = tx.apply("ledger", self.ledger._record_fill_locked,
                                 self.oid, "f1", 40, D(49), fee=D("0.40"),
                                 occurred_at=stamp, now=stamp)
                self.assertEqual(order.filled, 40)
                # Deliberately inconsistent expected order: checked book
                # operation must reject without committing the ledger.
                tx.apply("book", self.book._record_checked_buy_fill_locked,
                         self.oid, "f1", 40, D(49), fee=D("0.40"),
                         expected_order=("SPY", 99, D(50), D(48)))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(100000))
        with self.owner() as tx:
            order, book = self.post(tx, "f1", 40, D(49), D("0.40"), 1)
        self.assertEqual(order.filled, 40)
        self.assertEqual(book.cash, D("98039.60"))
