"""Standalone writer acknowledgement containment, not OMS authorization."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations


class FaultConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        fault = getattr(self, "faults", {}).pop(sql, None)
        if fault and fault[0] == "before":
            raise fault[1]
        result = super().execute(sql, parameters)
        if fault:
            raise fault[1]
        return result


class LegacyWriterAcknowledgementTests(unittest.TestCase):
    def test_begin_commit_and_rollback_acknowledgements(self):
        scenarios = (
            ("BEGIN IMMEDIATE", "before", None),
            ("BEGIN IMMEDIATE", "after", None),
            ("BEGIN IMMEDIATE", "after", "before"),
            ("COMMIT", "before", None),
            ("COMMIT", "after", None),
            ("COMMIT", "before", "before"),
            ("COMMIT", "before", "after"),
        )
        for owner_type in (OfflineReservations, OrderLedger):
            for journal in ("DELETE", "WAL"):
                for sql, timing, rollback in scenarios:
                    with self.subTest(owner=owner_type.__name__, journal=journal,
                                      sql=sql, timing=timing, rollback=rollback):
                        with tempfile.TemporaryDirectory() as root:
                            path = Path(root) / "book.db"
                            db = sqlite3.connect(path, isolation_level=None,
                                                 factory=FaultConnection)
                            try:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode=" + journal
                                ).fetchone()[0].upper(), journal)
                                db.execute("CREATE TABLE book (value INTEGER)")
                                db.execute("INSERT INTO book VALUES (500100)")
                                owner = owner_type.__new__(owner_type)
                                owner._db = db
                                primary = OSError("injected acknowledgement")
                                db.faults = {sql: (timing, primary)}
                                if rollback:
                                    db.faults["ROLLBACK"] = (
                                        rollback, OSError("injected rollback"))
                                with self.assertRaises(OSError) as raised:
                                    with owner._write():
                                        if sql == "BEGIN IMMEDIATE":
                                            self.fail("owner yielded on failed BEGIN")
                                        db.execute("UPDATE book SET value=1000200")
                                self.assertIs(raised.exception, primary)
                                if rollback:
                                    self.assertTrue(any(
                                        "rollback/state check failed" in note
                                        for note in primary.__notes__))
                                    with self.assertRaises(sqlite3.ProgrammingError):
                                        db.execute("SELECT 1")
                                else:
                                    self.assertFalse(db.in_transaction)
                            finally:
                                db.close()
                            reader = sqlite3.connect(path)
                            try:
                                expected = (1000200 if sql == "COMMIT"
                                            and timing == "after" else 500100)
                                self.assertEqual(reader.execute(
                                    "SELECT value FROM book").fetchone(), (expected,))
                                self.assertEqual(reader.execute(
                                    "PRAGMA integrity_check").fetchone(), ("ok",))
                            finally:
                                reader.close()

    def test_nested_writer_does_not_rollback_caller(self):
        for owner_type in (OfflineReservations, OrderLedger):
            with self.subTest(owner=owner_type.__name__):
                db = sqlite3.connect(":memory:", isolation_level=None)
                try:
                    db.execute("CREATE TABLE book (value INTEGER)")
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("INSERT INTO book VALUES (7)")
                    owner = owner_type.__new__(owner_type)
                    owner._db = db
                    with self.assertRaisesRegex(FinancialTransactionError,
                                                "NESTED_FINANCIAL_TRANSACTION"):
                        with owner._write():
                            self.fail("nested owner yielded")
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(db.execute(
                        "SELECT value FROM book").fetchone(), (7,))
                    db.execute("ROLLBACK")
                    self.assertEqual(db.execute("SELECT value FROM book").fetchall(), [])
                finally:
                    db.close()
