from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_operation_receipt import (
    _RECEIPT_DDL, _append_receipt_locked, _receipt_history_locked, _receipt_row,
)
from alphora._financial_preflight import (
    _catalog, _financial_state_commitment_locked,
)
from alphora._financial_transaction import _financial_write


class FinancialOperationReceiptTests(unittest.TestCase):
    def fixture(self, path, journal):
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute("CREATE TABLE obligations (amount TEXT NOT NULL)")
        db.execute(_RECEIPT_DDL)
        return db

    def arguments(self, revision, prior, operation):
        return dict(portfolio="portfolio", authority="authority", epoch="epoch",
                    revision=revision, prior=prior, operation=operation,
                    request_digest="a"*64)

    def test_receipt_and_obligation_share_commit_or_rollback(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "financial.db"
                with closing(self.fixture(path, journal)) as db:
                    # Reference fixture; production must supply a separately
                    # provisioned trusted catalog.
                    catalog = _catalog(db)
                    snapshot = lambda: tuple(db.execute("SELECT amount FROM obligations"))
                    receipts = lambda: _receipt_history_locked(db, catalog)
                    components = {"obligations": snapshot, "receipts": receipts}
                    with _financial_write(db, components) as tx:
                        prior = tx.check(_financial_state_commitment_locked, db, catalog)
                        tx.apply("obligations", db.execute,
                                 "INSERT INTO obligations VALUES ('5001.00')")
                        first = tx.apply("receipts", partial(_append_receipt_locked, db, catalog,
                                                     **self.arguments(0, prior, "op1")))
                        successor = tx.check(_financial_state_commitment_locked, db, catalog)
                        self.assertNotEqual(prior, successor)
                    with self.assertRaisesRegex(RuntimeError, "interrupt"):
                        with _financial_write(db, components) as tx:
                            self.assertEqual(tx.check(_financial_state_commitment_locked,
                                                      db, catalog), successor)
                            tx.apply("obligations", db.execute,
                                     "INSERT INTO obligations VALUES ('1000.00')")
                            tx.apply("receipts", partial(_append_receipt_locked, db, catalog,
                                                     **self.arguments(1, successor, "op2")))
                            raise RuntimeError("interrupt")
                    with _financial_write(db, components) as tx:
                        self.assertEqual(tx.check(_financial_state_commitment_locked,
                                                  db, catalog), successor)
                        self.assertEqual(receipts(), (first,))
                        tx.apply("obligations", db.execute,
                                 "INSERT INTO obligations VALUES ('1000.00')")
                        second = tx.apply("receipts", partial(_append_receipt_locked, db, catalog,
                                                     **self.arguments(1, successor, "op2")))
                        final = tx.check(_financial_state_commitment_locked, db, catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as cold:
                    cold.execute("BEGIN")
                    self.assertEqual(_receipt_history_locked(cold, catalog), (first, second))
                    self.assertEqual(_financial_state_commitment_locked(cold, catalog), final)
                    self.assertEqual(cold.execute(
                        "SELECT amount FROM obligations ORDER BY rowid").fetchall(),
                        [("5001.00",), ("1000.00",)])
                    self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    cold.execute("ROLLBACK")

    def test_duplicate_gap_conflict_and_schema_mismatch_refuse_append(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "financial.db"
                with closing(self.fixture(path, journal)) as db:
                    catalog = _catalog(db)
                    first = self.arguments(0, "b"*64, "op1")
                    with self.assertRaises(ValueError):
                        _append_receipt_locked(db, catalog, **first)
                    db.execute("BEGIN IMMEDIATE")
                    receipt = _append_receipt_locked(db, catalog, **first)
                    for bad in (first, dict(first, request_digest="c"*64),
                                dict(first, revision=1), dict(first, operation="other"),
                                dict(first, revision=2, operation="other"),
                                dict(first, revision=1, operation="other", authority="different"),
                                dict(first, revision=1, operation="other", epoch="different"),
                                dict(first, revision=True), dict(first, prior="not-a-digest")):
                        changes = db.total_changes
                        with self.assertRaises(ValueError):
                            _append_receipt_locked(db, catalog, **bad)
                        self.assertEqual(db.total_changes, changes)
                    self.assertEqual(_receipt_history_locked(db, catalog), (receipt,))
                    db.execute("COMMIT")
                    db.execute("CREATE TABLE unexpected (x TEXT)")
                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(ValueError):
                        _append_receipt_locked(db, catalog,
                                               **self.arguments(1, "c"*64, "op2"))
                    db.execute("ROLLBACK")

    def test_mixed_epoch_history_rejected_on_cold_read_and_append(self):
        for journal in ("DELETE", "WAL"):
            for first, second in (("epoch-a", "epoch-b"), ("epoch-b", "epoch-a")):
                with (self.subTest(journal=journal, first=first),
                      tempfile.TemporaryDirectory() as directory):
                    path = Path(directory) / "financial.db"
                    with closing(self.fixture(path, journal)) as db:
                        catalog = _catalog(db)
                        db.execute("BEGIN IMMEDIATE")
                        one = _append_receipt_locked(db, catalog,
                            **dict(self.arguments(0, "b"*64, "op1"), epoch=first))
                        two = _receipt_row(
                            **dict(self.arguments(1, "c"*64, "op2"), epoch=second))
                        # Test-only malformed persisted history.
                        db.execute("INSERT INTO financial_operation_receipts_v1 "
                                   "VALUES (?,?,?,?,?,?,?)", two)
                        db.execute("COMMIT")
                    with closing(sqlite3.connect(path, isolation_level=None)) as cold:
                        cold.execute("BEGIN IMMEDIATE")
                        before = cold.total_changes
                        for epoch in (first, second):
                            with self.assertRaises(ValueError):
                                _receipt_history_locked(cold, catalog)
                            with self.assertRaises(ValueError):
                                _append_receipt_locked(cold, catalog,
                                    **dict(self.arguments(2, "d"*64, "op3"), epoch=epoch))
                        self.assertEqual(cold.total_changes, before)
                        self.assertEqual(tuple(cold.execute(
                            "SELECT * FROM financial_operation_receipts_v1 ORDER BY successor")),
                            (one, two))
                        cold.execute("ROLLBACK")


if __name__ == "__main__":
    unittest.main()
