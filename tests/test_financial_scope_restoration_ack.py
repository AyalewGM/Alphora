"""Scope reauthorization acknowledgement faults; not runtime admission."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _SqlScope, _scoped_financial_write


class ScopeFaultConnection(sqlite3.Connection):
    fault = None

    def set_authorizer(self, callback):
        fault = self.fault if callback is not None else None
        if fault:
            self.fault = None
            if fault[0] == "before":
                raise fault[1]
        result = super().set_authorizer(callback)
        if fault:
            raise fault[1]
        return result


class ScopeRestorationAckTests(unittest.TestCase):
    def open_fixture(self, path, mode):
        db = sqlite3.connect(path, isolation_level=None,
                             factory=ScopeFaultConnection)
        self.assertEqual(db.execute("PRAGMA journal_mode=" + mode)
                         .fetchone()[0].upper(), mode)
        db.execute("CREATE TABLE book (value INTEGER)")
        db.execute("INSERT INTO book VALUES (7)")
        return db

    def verify_cold(self, path):
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT value FROM book").fetchall(), [(7,)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_restore_failure_preserves_original_and_rolls_back(self):
        for mode in ("DELETE", "WAL"):
            for timing in ("before", "after"):
                for primary_failure in (False, True):
                    with self.subTest(mode=mode, timing=timing, primary=primary_failure):
                        with tempfile.TemporaryDirectory() as root:
                            path = Path(root) / "book.db"
                            with closing(self.open_fixture(path, mode)) as db:
                                primary = OSError("injected financial operation")
                                restore = OSError("injected scope restoration")
                                reads = {"book": lambda: tuple(db.execute("SELECT value FROM book"))}
                                def operation():
                                    db.execute("UPDATE book SET value=8")
                                    db.fault = (timing, restore)
                                    if primary_failure:
                                        raise primary
                                with self.assertRaises(OSError) as caught:
                                    with _scoped_financial_write(db, reads, {"book": ("book",)}) as tx:
                                        tx.apply("book", operation)
                                self.assertIs(caught.exception, primary if primary_failure else restore)
                                if primary_failure:
                                    self.assertTrue(any("scope restoration failed" in note
                                                        for note in primary.__notes__))
                                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                                    tx.apply("book", db.execute, "UPDATE book SET value=9")
                            self.verify_cold(path)

    def test_entry_ack_failure_restores_owner_scope_without_yielding(self):
        for mode in ("DELETE", "WAL"):
            for timing in ("before", "after"):
                with self.subTest(mode=mode, timing=timing):
                    with tempfile.TemporaryDirectory() as root:
                        path = Path(root) / "book.db"
                        with closing(self.open_fixture(path, mode)) as db:
                            guard = _SqlScope(db)
                            db.set_authorizer(guard.authorize)
                            db.set_progress_handler(guard.progress, 1)
                            db.execute("BEGIN IMMEDIATE")
                            primary = OSError("injected scope entry")
                            db.fault = (timing, primary)
                            with self.assertRaises(OSError) as caught:
                                with guard.scope(("book",)):
                                    self.fail("scope entered after failed acknowledgement")
                            self.assertIs(caught.exception, primary)
                            self.assertTrue(guard.owner)
                            self.assertEqual(guard.allowed, frozenset())
                            self.assertTrue(guard.denied)
                            db.execute("ROLLBACK")
                        self.verify_cold(path)
