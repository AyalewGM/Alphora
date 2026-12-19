"""Synthetic SQLite contract for the existing common transaction primitive.

No real book, ledger, venue adapter, session activation or order dispatch.
The three component tables are deliberately minimal test doubles.
"""
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alphora._financial_transaction import (
    FinancialTransactionError, _financial_write,
)

COMPONENTS = ("book", "ledger", "venue")


def snapshots(db):
    return {name: lambda name=name: tuple(db.execute(
        "SELECT value FROM " + name + " ORDER BY id"))
        for name in COMPONENTS}


def write(db, name, value):
    db.execute("UPDATE " + name + " SET value=? WHERE id=1", (value,))


class CommonFinancialSeamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        for name in COMPONENTS:
            self.db.execute("CREATE TABLE " + name +
                            "(id INTEGER PRIMARY KEY, value INTEGER NOT NULL)")
            self.db.execute("INSERT INTO " + name + " VALUES (1, 0)")
        self.reads = snapshots(self.db)

    def state(self):
        reader = sqlite3.connect(self.path)
        try:
            return tuple(reader.execute("SELECT value FROM " + name).fetchone()[0]
                         for name in COMPONENTS)
        finally:
            reader.close()

    def test_three_components_commit_together(self):
        with _financial_write(self.db, self.reads) as tx:
            for i, name in enumerate(COMPONENTS, 1):
                tx.apply(name, write, self.db, name, i)
            self.assertEqual(tx.check(self.reads["venue"]), ((3,),))
            self.assertEqual(self.state(), (0, 0, 0))
        self.assertEqual(self.state(), (1, 2, 3))
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            tx.apply("book", write, self.db, "book", 99)

    def test_caught_sibling_write_poison_rolls_back_all(self):
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.reads) as tx:
                tx.apply("book", write, self.db, "book", 1)

                def illegal():
                    write(self.db, "ledger", 2)
                    write(self.db, "venue", 3)

                with self.assertRaisesRegex(FinancialTransactionError,
                                            "WRITE_MISMATCH:venue"):
                    tx.apply("ledger", illegal)
        self.assertEqual(self.state(), (0, 0, 0))
        self.assertFalse(self.db.in_transaction)

    def test_caught_read_only_net_zero_write_poison(self):
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.reads) as tx:
                tx.apply("book", write, self.db, "book", 1)

                def illegal():
                    write(self.db, "venue", 9)
                    write(self.db, "venue", 0)

                with self.assertRaisesRegex(FinancialTransactionError,
                                            "READ_ONLY_WRITE"):
                    tx.check(illegal)
        self.assertEqual(self.state(), (0, 0, 0))

    def test_late_unregistered_write_aborts_commit(self):
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "WRITE_MISMATCH:venue"):
            with _financial_write(self.db, self.reads) as tx:
                tx.apply("book", write, self.db, "book", 1)
                write(self.db, "venue", 3)
        self.assertEqual(self.state(), (0, 0, 0))

    def test_hard_death_before_and_after_commit(self):
        child = """
import os
import sqlite3
import sys
from alphora._financial_transaction import _financial_write
db = sqlite3.connect(sys.argv[1], isolation_level=None)
names = ("book", "ledger", "venue")
reads = {name: lambda name=name: tuple(db.execute(
    "SELECT value FROM " + name)) for name in names}
with _financial_write(db, reads) as tx:
    for i, name in enumerate(names, 1):
        tx.apply(name, db.execute, "UPDATE " + name + " SET value=?", (i,))
    if sys.argv[2] == "before":
        os._exit(73)
os._exit(73)
"""
        for mode in ("DELETE", "WAL"):
            with self.subTest(journal_mode=mode):
                self.assertEqual(self.db.execute(
                    "PRAGMA journal_mode=" + mode).fetchone()[0].upper(), mode)
                for name in COMPONENTS:
                    write(self.db, name, 0)
                for cut, expected in (("before", (0, 0, 0)),
                                      ("after", (1, 2, 3))):
                    result = subprocess.run(
                        [sys.executable, "-c", child, str(self.path), cut],
                        capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 73, result.stderr)
                    self.assertEqual(self.state(), expected)
                    # A fresh writer can acquire the abandoned lock.
                    self.db.execute("BEGIN IMMEDIATE")
                    self.db.execute("ROLLBACK")
                    self.assertEqual(self.state(), expected)
