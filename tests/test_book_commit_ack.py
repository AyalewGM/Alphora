"""Fault-injected legacy book writes; not common-owner recovery authority."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.reservations import OfflineReservations


class _CommitFaultConnection(sqlite3.Connection):
    fault = None
    rollback_attempts = 0

    def execute(self, sql, parameters=()):
        if sql == "ROLLBACK":
            self.rollback_attempts += 1
        if sql == "COMMIT" and self.fault is not None:
            fault, self.fault = self.fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected book commit acknowledgement failure")
        return super().execute(sql, parameters)


class BookCommitAckTests(unittest.TestCase):
    def _case(self, operation, mode, fault):
        session = "2026-11-02"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.sqlite"
            with closing(OfflineReservations(path, session_id=session,
                                             storage_mode="create")) as book:
                token = book.begin_reconciliation() if operation == "fatal" else None
                before = tuple(book._db.iterdump())
                book.close()
                # DELETE is an injected test condition, not a runtime policy.
                book._db = sqlite3.connect(path, isolation_level=None,
                                           factory=_CommitFaultConnection)
                db = book._db
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                                 (mode.lower(),))
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA foreign_keys=ON")
                db.fault = fault
                with self.assertRaisesRegex(sqlite3.OperationalError,
                                            "injected book commit acknowledgement failure"):
                    if operation == "checking":
                        book.begin_reconciliation()
                    elif operation == "fatal":
                        book.finish_reconciliation(token, fatal=True)
                    else:
                        book.halt()
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.rollback_attempts, int(fault == "before"))
            with closing(OfflineReservations(path, session_id=session,
                                             storage_mode="reopen")) as reopened:
                state, saved_token = reopened._guard_state()
                halt = reopened._meta("halted")
                if fault == "before":
                    self.assertEqual(tuple(reopened._db.iterdump()), before)
                    self.assertEqual((state, saved_token),
                                     ("CHECKING", token) if operation == "fatal"
                                     else ("CLEAR", None))
                    self.assertEqual(halt, "0")
                    self.assertEqual(reopened.snapshot().halted, operation == "fatal")
                elif operation == "checking":
                    self.assertEqual(state, "CHECKING")
                    self.assertIsNotNone(saved_token)
                    self.assertTrue(reopened.snapshot().halted)
                    # The lost token must not be recovered by a new check.
                    self.assertIsNone(reopened.begin_reconciliation())
                    self.assertTrue(reopened.finish_reconciliation(None, fatal=False))
                    self.assertEqual(reopened._guard_state(), (state, saved_token))
                elif operation == "fatal":
                    self.assertEqual((state, saved_token), ("FATAL", None))
                    self.assertTrue(reopened.snapshot().halted)
                    with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
                        reopened.finish_reconciliation(token, fatal=False)
                    self.assertEqual(reopened._guard_state(), ("FATAL", None))
                else:
                    self.assertEqual((state, saved_token), ("CLEAR", None))
                    self.assertEqual(halt, "1")
                    self.assertTrue(reopened.snapshot().halted)
                    reopened.halt()
                    self.assertTrue(reopened.snapshot().halted)
                self.assertEqual(reopened._db.execute("PRAGMA integrity_check").fetchall(),
                                 [("ok",)])

    def test_checking_commit_ack(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("checking", mode, fault)

    def test_fatal_commit_ack(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("fatal", mode, fault)

    def test_manual_halt_commit_ack(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("halt", mode, fault)
