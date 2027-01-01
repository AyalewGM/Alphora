"""Fault injection for common and scoped owners, not runtime admission."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError, _financial_write
from alphora._scoped_financial_transaction import _scoped_financial_write


class FaultConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        timing = getattr(self, "faults", {}).pop(sql, None)
        error = getattr(self, "errors", {}).get(sql)
        if timing == "before":
            raise error
        result = super().execute(sql, parameters)
        if timing == "after":
            raise error
        return result

    def close(self):
        if getattr(self, "fail_close", False):
            raise OSError("injected close failure")
        return super().close()


class FinancialOwnerAcknowledgementTests(unittest.TestCase):
    def test_commit_and_rollback_acknowledgements(self):
        for journal in ("DELETE", "WAL"):
            for scoped in (False, True):
                for commit, rollback in (("before", None), ("after", None),
                                         ("before", "before"), ("before", "after")):
                    with self.subTest(journal=journal, scoped=scoped,
                                      commit=commit, rollback=rollback):
                        self._exercise(journal, scoped, commit, rollback)

    def _exercise(self, journal, scoped, commit, rollback):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "book.db"
            db = sqlite3.connect(path, isolation_level=None, factory=FaultConnection)
            try:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + journal)
                                 .fetchone()[0].upper(), journal)
                db.execute("CREATE TABLE book (value INTEGER)")
                db.execute("INSERT INTO book VALUES (7)")
                reads = {"book": lambda: tuple(db.execute("SELECT value FROM book"))}
                owner = (_scoped_financial_write(db, reads, {"book": ("book",)})
                         if scoped else _financial_write(db, reads))
                primary = OSError("injected commit acknowledgement")
                db.errors = {"COMMIT": primary, "ROLLBACK": OSError("injected rollback")}
                db.faults = {"COMMIT": commit}
                if rollback:
                    db.faults["ROLLBACK"] = rollback
                with self.assertRaises(OSError) as raised:
                    with owner as tx:
                        tx.apply("book", db.execute, "UPDATE book SET value=8")
                self.assertIs(raised.exception, primary)
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    tx.apply("book", db.execute, "UPDATE book SET value=9")
                if rollback:
                    self.assertTrue(any("rollback/state check failed" in n
                                        for n in primary.__notes__))
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute("COMMIT")
                    if scoped:
                        self.assertEqual(sum("handler cleanup failed" in n
                                             for n in primary.__notes__), 2)
                else:
                    self.assertFalse(db.in_transaction)
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("ROLLBACK")
                reader = sqlite3.connect(path)
                try:
                    self.assertEqual(reader.execute("SELECT value FROM book").fetchone(),
                                     (8 if commit == "after" else 7,))
                    self.assertEqual(reader.execute("PRAGMA integrity_check").fetchone(),
                                     ("ok",))
                finally:
                    reader.close()
            finally:
                db.close()

    def test_disposal_failure_preserves_error_but_not_recovery(self):
        # This is explicitly not proof of persistent quarantine.
        db = sqlite3.connect(":memory:", isolation_level=None, factory=FaultConnection)
        try:
            db.execute("CREATE TABLE book (value INTEGER)")
            db.execute("INSERT INTO book VALUES (7)")
            reads = {"book": lambda: tuple(db.execute("SELECT value FROM book"))}
            primary = OSError("injected commit")
            db.errors = {"COMMIT": primary, "ROLLBACK": OSError("injected rollback")}
            db.faults = {"COMMIT": "before", "ROLLBACK": "before"}
            db.fail_close = True
            with self.assertRaises(OSError) as raised:
                with _financial_write(db, reads) as tx:
                    tx.apply("book", db.execute, "UPDATE book SET value=8")
            self.assertIs(raised.exception, primary)
            self.assertTrue(any("connection close failed" in n for n in primary.__notes__))
            with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                tx.apply("book", db.execute, "UPDATE book SET value=9")
            self.assertTrue(db.in_transaction)
        finally:
            db.fail_close = False
            db.close()
