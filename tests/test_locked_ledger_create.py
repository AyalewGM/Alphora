"""Actual ledger participation in the scoped owner; no dispatch or risk admission."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import LedgerIntegrityError, OrderLedger
from alphora.reservations import OfflineReservations


class LockedLedgerCreateTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "shared.db"
        book = OfflineReservations(self.path, session_id="2026-12-06")
        book.close()
        self.ledger = OrderLedger(self.path, session_id="2026-12-06")
        self.addCleanup(lambda: self.ledger.close())
        self.oid = "a" * 64
        self.kwargs = dict(symbol="SPY", side="BUY", qty=100,
                           limit_price=D("50"), stop_price=D("48"),
                           now=datetime(2026, 12, 6, 15, tzinfo=timezone.utc))

    def book_rows(self):
        # Observe the real book tables through the owner's same connection.
        # This fixture does NOT mutate the book or authorize an order.
        return tuple(tuple(self.ledger._db.execute(query)) for query in (
            "SELECT * FROM book_meta ORDER BY key",
            "SELECT * FROM buy_intents ORDER BY id",
            "SELECT * FROM hypothetical_fills ORDER BY id",
            "SELECT * FROM hypothetical_sells ORDER BY id",
            "SELECT * FROM reconciliation_guard ORDER BY id",
        ))

    def owner(self):
        return _scoped_financial_write(
            self.ledger._db,
            {"ledger": self.ledger._transaction_rows, "book": self.book_rows},
            {"ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
             "book": ("book_meta", "buy_intents", "hypothetical_fills",
                      "hypothetical_sells", "reconciliation_guard")},
        )

    def test_actual_ledger_create_and_exact_retry_under_owner(self):
        before = self.book_rows()
        with self.assertRaisesRegex(RuntimeError, "LEDGER_TRANSACTION_REQUIRED"):
            self.ledger._create_locked(self.oid, **self.kwargs)
        with self.owner() as tx:
            created = tx.apply("ledger", self.ledger._create_locked,
                               self.oid, **self.kwargs)
            self.assertEqual(created.status, "CREATED")
            first_rows = tx.check(self.ledger._transaction_rows)
            self.assertEqual(tx.apply("ledger", self.ledger._create_locked,
                                      self.oid, **self.kwargs), created)
            self.assertEqual(tx.check(self.ledger._transaction_rows), first_rows)
        self.assertEqual(self.book_rows(), before)
        self.ledger.close()
        self.ledger = OrderLedger(self.path, session_id="2026-12-06")
        self.assertEqual(self.ledger.get(self.oid), created)
        self.assertEqual(self.ledger._transaction_rows(), first_rows)
        self.assertEqual(self.book_rows(), before)

    def test_late_failure_rolls_back_actual_order_and_event(self):
        before = tuple(self.ledger._db.iterdump())
        with self.assertRaisesRegex(ValueError, "synthetic late failure"):
            with self.owner() as tx:
                tx.apply("ledger", self.ledger._create_locked,
                         self.oid, **self.kwargs)
                raise ValueError("synthetic late failure")
        self.ledger.close()
        self.ledger = OrderLedger(self.path, session_id="2026-12-06")
        self.assertEqual(tuple(self.ledger._db.iterdump()), before)
        self.assertIsNone(self.ledger.get(self.oid))

    def test_allowed_table_unexpected_order_write_rolls_back(self):
        sibling = "b" * 64
        self.ledger.create(sibling, **self.kwargs)
        before = tuple(self.ledger._db.iterdump())
        append = self.ledger._append_event

        def corrupt_sibling(*args):
            append(*args)
            self.ledger._db.execute(
                "UPDATE orders SET symbol='QQQ' WHERE client_order_id=?", (sibling,))

        with patch.object(self.ledger, "_append_event", side_effect=corrupt_sibling):
            with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_WRITE_MISMATCH"):
                with self.owner() as tx:
                    tx.apply("ledger", self.ledger._create_locked,
                             self.oid, **self.kwargs)
        self.assertEqual(tuple(self.ledger._db.iterdump()), before)
        self.assertIsNone(self.ledger.get(self.oid))
        self.assertEqual(self.ledger.get(sibling).symbol, "SPY")

    def test_conflicting_retry_rolls_back_preceding_creation(self):
        before = tuple(self.ledger._db.iterdump())
        with self.assertRaisesRegex(ValueError, "CONFLICTING_ORDER_ID"):
            with self.owner() as tx:
                tx.apply("ledger", self.ledger._create_locked,
                         self.oid, **self.kwargs)
                tx.apply("ledger", self.ledger._create_locked, self.oid,
                         **dict(self.kwargs, qty=101))
        self.assertEqual(tuple(self.ledger._db.iterdump()), before)
        self.assertIsNone(self.ledger.get(self.oid))

    def test_created_event_binds_immutable_order_on_retry_and_reopen(self):
        self.ledger.create(self.oid, **self.kwargs)
        original = tuple(self.ledger._db.iterdump())
        # All mutations are structurally valid and leave the event chain intact.
        for column, changed, restored, retry in (
            ("symbol", "QQQ", "SPY", {"symbol": "QQQ"}),
            ("side", "SELL", "BUY", {"side": "SELL"}),
            ("qty", 101, 100, {"qty": 101}),
            ("limit_price", "51", "50", {"limit_price": D("51")}),
            ("stop_price", None, "48", {"stop_price": None}),
            ("created_at", "2026-12-06T14:00:00+00:00",
             "2026-12-06T15:00:00+00:00", {}),
        ):
            with self.subTest(column=column):
                with sqlite3.connect(self.path) as other:
                    other.execute(f"UPDATE orders SET {column}=? WHERE client_order_id=?",
                                  (changed, self.oid))
                corrupted = tuple(self.ledger._db.iterdump())
                with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                    self.ledger.create(self.oid, **dict(self.kwargs, **retry))
                with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                    with self.owner() as tx:
                        tx.apply("ledger", self.ledger._create_locked, self.oid,
                                 **dict(self.kwargs, **retry))
                self.assertEqual(tuple(self.ledger._db.iterdump()), corrupted)
                with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                    OrderLedger(self.path, session_id="2026-12-06")
                with sqlite3.connect(self.path) as other:
                    other.execute(f"UPDATE orders SET {column}=? WHERE client_order_id=?",
                                  (restored, self.oid))
                self.assertEqual(tuple(self.ledger._db.iterdump()), original)
        with self.owner() as tx:
            self.assertEqual(tx.apply("ledger", self.ledger._create_locked,
                                      self.oid, **self.kwargs).symbol, "SPY")

    def test_order_without_created_event_is_refused_even_with_empty_chain(self):
        self.ledger.create(self.oid, **self.kwargs)
        with sqlite3.connect(self.path) as other:
            other.execute("DELETE FROM order_events")
            other.execute("DELETE FROM sqlite_sequence WHERE name='order_events'")
        corrupted = tuple(self.ledger._db.iterdump())
        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
            self.ledger.get(self.oid)
        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
            OrderLedger(self.path, session_id="2026-12-06")
        self.assertEqual(tuple(self.ledger._db.iterdump()), corrupted)
