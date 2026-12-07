"""Characterize noncommitting equity steps for a future common owner (#42).

No operational admission, broker, or rollover is enabled.
"""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class NoncommittingEquityStepTests(unittest.TestCase):
    def test_owner_controls_observation_and_halt_commit_or_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "equity.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(db.close)
            cp = SessionEquityCheckpoint(db)
            initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                   proven_new_book=True)
            args = dict(session_id=initial.session_id, equity=Decimal("98000"),
                        receipt="b" * 64, expected_revision=0)
            before = tuple(db.iterdump())
            with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
                cp._observe_locked(**args)
            with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
                cp._halt_locked()
            self.assertEqual(tuple(db.iterdump()), before)

            for operation in (lambda: cp._observe_locked(**args), cp._halt_locked):
                db.execute("BEGIN IMMEDIATE")
                statements = []
                db.set_trace_callback(statements.append)
                try:
                    changed = operation()
                    self.assertTrue(changed.halted)
                    self.assertEqual(changed.revision, 1)
                    self.assertTrue(db.in_transaction)
                    self.assertFalse(any(sql.strip().upper().startswith(
                        ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"))
                        for sql in statements))
                    other = sqlite3.connect(path)
                    try:
                        self.assertEqual(tuple(other.iterdump()), before)
                    finally:
                        other.close()
                finally:
                    db.set_trace_callback(None)
                    db.rollback()
                self.assertEqual(tuple(db.iterdump()), before)

            db.execute("BEGIN IMMEDIATE")
            changed = cp._observe_locked(**args)
            db.commit()
            other = sqlite3.connect(path)
            try:
                self.assertEqual(SessionEquityCheckpoint(other).snapshot(), changed)
                self.assertTrue(changed.halted)
            finally:
                other.close()
            db.close()
