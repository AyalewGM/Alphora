"""Characterize entry and post-commit acknowledgement; not admission authority."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError, _financial_write
from alphora._scoped_financial_transaction import _scoped_financial_write


class EntryCleanupFaultConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        fault = getattr(self, "sql_faults", {}).pop(sql, None)
        if fault and fault[0] == "before":
            raise fault[1]
        result = super().execute(sql, parameters)
        if fault:
            raise fault[1]
        return result

    def _remove(self, name, remove, *args):
        self.removals.append(name)
        fault = self.cleanup_faults.pop(name, None)
        if fault and fault[0] == "before":
            raise fault[1]
        result = remove(*args)
        if fault:
            raise fault[1]
        return result

    def set_authorizer(self, callback):
        if callback is None:
            return self._remove("authorizer", super().set_authorizer, callback)
        return super().set_authorizer(callback)

    def set_progress_handler(self, callback, n):
        if callback is None:
            return self._remove("progress", super().set_progress_handler, callback, n)
        return super().set_progress_handler(callback, n)


class FinancialEntryCleanupTests(unittest.TestCase):
    def _open(self, path, journal):
        db = sqlite3.connect(path, isolation_level=None,
                             factory=EntryCleanupFaultConnection)
        db.sql_faults = {}
        db.cleanup_faults = {}
        db.removals = []
        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal)
                         .fetchone()[0].upper(), journal)
        db.execute("CREATE TABLE book (value INTEGER)")
        db.execute("INSERT INTO book VALUES (7)")
        return db

    def _cold_read(self, path, expected):
        with sqlite3.connect(path) as reader:
            self.assertEqual(reader.execute("SELECT value FROM book").fetchall(),
                             [(expected,)])
            self.assertEqual(reader.execute("PRAGMA integrity_check").fetchone(),
                             ("ok",))
        reader.close()

    def test_begin_acknowledgement_never_yields_owner(self):
        for journal in ("DELETE", "WAL"):
            for scoped in (False, True):
                for begin, rollback in (("before", None), ("after", None),
                                        ("after", "before"), ("after", "after")):
                    with self.subTest(journal=journal, scoped=scoped,
                                      begin=begin, rollback=rollback):
                        with tempfile.TemporaryDirectory() as root:
                            path = Path(root) / "book.db"
                            db = self._open(path, journal)
                            try:
                                primary = OSError("injected BEGIN acknowledgement")
                                db.sql_faults["BEGIN IMMEDIATE"] = (begin, primary)
                                if rollback:
                                    db.sql_faults["ROLLBACK"] = (
                                        rollback, OSError("injected ROLLBACK acknowledgement"))
                                reads = {"book": lambda: tuple(db.execute(
                                    "SELECT value FROM book"))}
                                owner = (_scoped_financial_write(
                                    db, reads, {"book": ("book",)})
                                    if scoped else _financial_write(db, reads))
                                with self.assertRaises(OSError) as raised:
                                    with owner:
                                        self.fail("owner yielded after failed BEGIN")
                                self.assertIs(raised.exception, primary)
                                if scoped:
                                    self.assertEqual(db.removals, ["progress", "authorizer"])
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
                            self._cold_read(path, 7)

    def test_cleanup_failure_after_commit_is_not_rollback(self):
        # Both removals must be attempted. The owner has committed before
        # cleanup; do not retry the financial operation based on the exception.
        # Raw connection disposal/recovery authority belongs to the future
        # mandatory protected owner, not this scoped component.
        for journal in ("DELETE", "WAL"):
            for timing in ("before", "after"):
                for failed in (("progress",), ("authorizer",),
                               ("progress", "authorizer")):
                    with self.subTest(journal=journal, timing=timing, failed=failed):
                        with tempfile.TemporaryDirectory() as root:
                            path = Path(root) / "book.db"
                            db = self._open(path, journal)
                            try:
                                errors = {name: OSError("injected " + name)
                                          for name in failed}
                                db.cleanup_faults = {name: (timing, error)
                                                     for name, error in errors.items()}
                                reads = {"book": lambda: tuple(db.execute(
                                    "SELECT value FROM book"))}
                                with self.assertRaises(OSError) as raised:
                                    with _scoped_financial_write(
                                            db, reads, {"book": ("book",)}) as tx:
                                        tx.apply("book", db.execute,
                                                 "UPDATE book SET value=value+1")
                                self.assertIs(raised.exception, errors[failed[0]])
                                self.assertEqual(db.removals, ["progress", "authorizer"])
                                if len(failed) == 2:
                                    self.assertTrue(any(
                                        "handler cleanup failed" in note
                                        for note in raised.exception.__notes__))
                                self.assertFalse(db.in_transaction)
                                with self.assertRaisesRegex(
                                        FinancialTransactionError, "UNUSABLE"):
                                    tx.apply("book", db.execute,
                                             "UPDATE book SET value=value+1")
                            finally:
                                db.close()
                            self._cold_read(path, 8)
