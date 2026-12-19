"""Exact mutation acknowledgement, not financial runtime authorization (#42)."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class SessionCheckpointWriteVerificationTests(unittest.TestCase):
    def _case(self, mode, operation):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.db"
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                                 (mode.lower(),))
                store = SessionEquityCheckpoint(db)
                before = store.bootstrap("2026-12-16", D("100000"), "a" * 64,
                                         proven_new_book=True)
                def observe(checkpoint, equity, receipt, revision):
                    return checkpoint.observe(
                        session_id=before.session_id, equity=D(equity),
                        receipt=receipt * 64, expected_revision=revision,
                        reconciled=True, marks_verified=True)
                if operation == "rollover":
                    before = observe(store, "105000", "b", before.revision)
                    def invoke(checkpoint):
                        return checkpoint.rollover(
                            previous_session=before.session_id,
                            next_session="2026-12-17",
                            opening_equity=D("105000"), opening_receipt="c" * 64,
                            expected_revision=before.revision, reconciled=True,
                            zero_pending=True, verified_calendar=True)
                    tables = ("session_equity_rollovers",)
                elif operation == "fatal":
                    before = observe(store, "98000", "b", before.revision)
                    def invoke(checkpoint):
                        return checkpoint.halt(reason="FATAL")
                    tables = ("session_equity_halt_events",)
                else:
                    def invoke(checkpoint):
                        return observe(checkpoint, "98000", "b", before.revision)
                    tables = ("session_equity_marks", "session_equity_halt_events")

                # Actual SQLite IGNORE triggers suppress every requested write;
                # the previous checkpoint remains coherent, not corrupt.
                for i, table in enumerate(tables):
                    db.execute(f"CREATE TRIGGER suppress_{i} BEFORE INSERT ON {table} "
                               "BEGIN SELECT RAISE(IGNORE); END")
                db.execute("CREATE TRIGGER suppress_checkpoint BEFORE UPDATE "
                           "ON session_equity_checkpoint BEGIN SELECT RAISE(IGNORE); END")
                dump_before = tuple(db.iterdump())
                with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_WRITE_MISMATCH"):
                    invoke(store)
                self.assertFalse(db.in_transaction)
                self.assertEqual(store.snapshot(), before)
                self.assertEqual(tuple(db.iterdump()), dump_before)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), before)
                for i in range(len(tables)):
                    db.execute(f"DROP TRIGGER suppress_{i}")
                db.execute("DROP TRIGGER suppress_checkpoint")
                after = invoke(store)
                self.assertEqual(after.revision, before.revision + 1)
                if operation == "rollover":
                    self.assertEqual(after.session_id, "2026-12-17")
                    self.assertEqual(after.opening_equity, D("105000"))
                else:
                    self.assertTrue(after.halted)
                    if operation == "fatal":
                        self.assertEqual(after.permanent_veto_reason, "FATAL")
                dump_after = tuple(db.iterdump())
                self.assertEqual(invoke(store), after)
                self.assertEqual(tuple(db.iterdump()), dump_after)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_suppressed_loss_is_not_acknowledged(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                self._case(mode, "loss")

    def test_suppressed_fatal_after_loss_is_not_acknowledged(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                self._case(mode, "fatal")

    def test_suppressed_rollover_is_not_acknowledged(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                self._case(mode, "rollover")
