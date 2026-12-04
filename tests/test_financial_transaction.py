"""Actual book and ledger on one connection; no manager, venue or dispatch."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._financial_transaction import FinancialTransactionError, _financial_write
from alphora.orders import LedgerIntegrityError, OrderLedger
from alphora.reservations import OfflineReservations

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
OID = "a" * 64
TOKEN = "b" * 32


class SharedFinancialWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "shared.sqlite"
        self.book = OfflineReservations(self.path, session_id=SESSION)
        self.ledger = OrderLedger(self.path, session_id=SESSION)
        # Fixture-only binding; not a production owner constructor.
        self.book.close()
        self.book._db = self.ledger._db
        self.db = self.ledger._db
        self.addCleanup(self.ledger.close)
        self.snapshots = {"ledger": self.ledger._transaction_rows,
                          "book": self.book._transaction_rows}

    def create(self, tx):
        return tx.apply("ledger", self.ledger._create_locked, OID,
                        symbol="SPY", side="BUY", qty=100, limit_price=D("50"),
                        stop_price=D("48"), now=NOW)

    def guard(self, tx):
        return tx.apply("book", self.book._persist_guard, "CHECKING", TOKEN)

    def assert_reopened_empty(self):
        reader = sqlite3.connect(self.path)
        try:
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM orders").fetchone(), (0,))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM order_events").fetchone(), (0,))
            self.assertEqual(reader.execute("SELECT state,token FROM reconciliation_guard").fetchone(),
                             ("CLEAR", None))
            self.assertEqual(D(reader.execute(
                "SELECT value FROM book_meta WHERE key='cash'").fetchone()[0]), D("100000"))
        finally:
            reader.close()

    def test_caught_component_error_poison_and_retry(self):
        self.db.execute("CREATE TRIGGER fault BEFORE INSERT ON order_events "
                        "BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.guard(tx)
                with self.assertRaises(LedgerIntegrityError):
                    self.create(tx)
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    self.guard(tx)
        self.assert_reopened_empty()
        self.db.execute("DROP TRIGGER fault")
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(self.create(tx).status, "CREATED")
            self.guard(tx)
        self.assertEqual(self.ledger.get(OID).status, "CREATED")
        self.assertEqual(self.book._guard_state(), ("CHECKING", TOKEN))
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            self.guard(tx)

    def test_actual_sibling_mutation_in_both_directions(self):
        fixtures = (
            ("AFTER INSERT ON orders BEGIN UPDATE reconciliation_guard "
             "SET state='FATAL',token=NULL; END", "book", (self.create,)),
            ("AFTER UPDATE ON reconciliation_guard BEGIN UPDATE orders "
             "SET qty=99; END", "ledger", (self.create, self.guard)),
        )
        for ddl, component, actions in fixtures:
            with self.subTest(component=component):
                self.db.execute("CREATE TRIGGER fault " + ddl)
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    with _financial_write(self.db, self.snapshots) as tx:
                        for action in actions[:-1]:
                            action(tx)
                        with self.assertRaisesRegex(FinancialTransactionError,
                                                    "MISMATCH:" + component):
                            actions[-1](tx)
                self.assert_reopened_empty()
                self.db.execute("DROP TRIGGER fault")

    def test_final_check_rejects_late_write_and_nested_owner(self):
        with self.assertRaisesRegex(FinancialTransactionError, "MISMATCH:book"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.create(tx)
                self.db.execute("UPDATE reconciliation_guard SET state='FATAL',token=NULL")
        self.assert_reopened_empty()
        with _financial_write(self.db, self.snapshots) as tx:
            with self.assertRaisesRegex(FinancialTransactionError, "NESTED"):
                with _financial_write(self.db, self.snapshots):
                    self.fail("nested owner entered")
            self.create(tx)
        self.assertEqual(self.ledger.get(OID).qty, 100)
