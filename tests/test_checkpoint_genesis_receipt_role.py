"""Synthetic receipt-role checks, not authentication or runtime admission."""
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint

SESSION = "2026-12-16"
OPEN = "a" * 64
MARK = "b" * 64


class GenesisReceiptRoleTests(unittest.TestCase):
    def test_initial_opening_receipt_cannot_be_observed_as_mark(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "checkpoint.db"
                with sqlite3.connect(path, isolation_level=None) as db:
                    db.execute("PRAGMA journal_mode=" + mode)
                    store = SessionEquityCheckpoint(db)
                    start = store.bootstrap(SESSION, D("100000"), OPEN,
                                            proven_new_book=True)
                    for equity in (D("100000"), D("98000")):
                        with self.assertRaisesRegex(ValueError, "SESSION_MARK_RECEIPT_REUSED"):
                            store.observe(session_id=SESSION, equity=equity,
                                          receipt=OPEN, expected_revision=0,
                                          reconciled=True, marks_verified=True)
                        self.assertEqual(store.snapshot(), start)
                    halted = store.observe(session_id=SESSION, equity=D("98000"),
                                           receipt=MARK, expected_revision=0,
                                           reconciled=True, marks_verified=True)
                    self.assertTrue(halted.halted)
                db.close()
                with sqlite3.connect(path, isolation_level=None) as db:
                    store = SessionEquityCheckpoint(db)
                    self.assertEqual(store.snapshot(), halted)
                    self.assertEqual(store.observe(
                        session_id=SESSION, equity=D("98000"), receipt=MARK,
                        expected_revision=0, reconciled=True, marks_verified=True), halted)
                db.close()

    def test_cold_reader_rejects_coherent_aliased_genesis_mark(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "checkpoint.db"
                with sqlite3.connect(path, isolation_level=None) as db:
                    db.execute("PRAGMA journal_mode=" + mode)
                    store = SessionEquityCheckpoint(db)
                    store.bootstrap(SESSION, D("100000"), OPEN, proven_new_book=True)
                    # Model an older writer which accepted this role collision.
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("INSERT INTO session_equity_marks VALUES (?,?,?,?,?)",
                               (SESSION, OPEN, "100000", 1, 1))
                    db.execute("UPDATE session_equity_checkpoint SET "
                               "last_mark_receipt=?, revision=1, observations=1", (OPEN,))
                    db.execute("COMMIT")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                db.close()
                with sqlite3.connect(path, isolation_level=None) as db:
                    with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                        SessionEquityCheckpoint(db).snapshot()
                db.close()
