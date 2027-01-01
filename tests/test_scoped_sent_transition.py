"""Provisional SENT claim under the existing scoped financial writer.

Synthetic local ledger records only: no venue, dispatch, or admission authority.
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations


class ScopedSentTransitionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "common.sqlite"
        self.session = "2026-11-02"
        self.now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        self.first, self.second = "a" * 64, "b" * 64
        try:
            for ident in (self.first, self.second):
                self.ledger.create(ident, symbol="SPY", side="BUY", qty=1,
                                   limit_price=D(50), stop_price=D(48),
                                   now=self.now)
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

    def claim(self, tx, ident):
        return tx.apply("ledger", self.ledger._mark_sent_locked, ident,
                        now=self.now, require_dispatch_slot=True)

    def rows(self):
        return tuple(self.book._db.iterdump())

    def test_claim_is_provisional_until_outer_commit_and_reopens(self):
        book_before = self.book.snapshot()
        before = self.rows()
        with self.assertRaisesRegex(RuntimeError, "LEDGER_TRANSACTION_REQUIRED"):
            self.ledger._mark_sent_locked(self.first, now=self.now,
                                          require_dispatch_slot=True)
        self.assertEqual(self.rows(), before)
        with self.owner() as tx:
            result = self.claim(tx, self.first)
            self.assertEqual(result.status, "SENT")
            observer = sqlite3.connect(self.path)
            try:
                self.assertEqual(observer.execute(
                    "SELECT status FROM orders WHERE client_order_id=?",
                    (self.first,)).fetchone(), ("CREATED",))
            finally:
                observer.close()
        other = OrderLedger(self.path, session_id=self.session)
        try:
            self.assertEqual(other.get(self.first), result)
            self.assertEqual(other.get(self.second).status, "CREATED")
            self.assertEqual(self.book.snapshot(), book_before)
            committed = self.rows()
            self.assertEqual(other.mark_sent(self.first, now=self.now), result)
            with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                other.mark_sent(self.first, now=self.now, require_dispatch_slot=True)
            with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                other.mark_sent(self.second, now=self.now, require_dispatch_slot=True)
            self.assertEqual(self.rows(), committed)
        finally:
            other.close()

    def test_caught_second_claim_poison_rolls_back_first(self):
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                self.assertEqual(self.claim(tx, self.first).status, "SENT")
                with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                    self.claim(tx, self.second)
        self.assertEqual(self.rows(), before)
        other = OrderLedger(self.path, session_id=self.session)
        try:
            for ident in (self.first, self.second):
                self.assertEqual(other.get(ident).status, "CREATED")
        finally:
            other.close()
        with self.owner() as tx:
            self.assertEqual(self.claim(tx, self.second).status, "SENT")
        self.assertEqual(self.ledger.get(self.first).status, "CREATED")
        self.assertEqual(self.ledger.get(self.second).status, "SENT")
