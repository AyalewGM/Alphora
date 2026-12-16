"""Synthetic checkpoint provenance tests; no runtime rollover authorization."""
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from alphora.session_equity import SessionEquityCheckpoint


class CheckpointTempShadowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "checkpoint.sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.store = SessionEquityCheckpoint(self.db)
        self.store.bootstrap("2026-11-02", D("100000"), "a" * 64,
                             proven_new_book=True)

    def shadow(self):
        for name in ("session_equity_checkpoint", "session_equity_genesis",
                     "session_equity_marks", "session_equity_rollovers",
                     "session_equity_halt_events"):
            self.db.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM main.{name}")

    def persistent_snapshot(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        try:
            return SessionEquityCheckpoint(other).snapshot()
        finally:
            other.close()

    def test_shadow_cannot_hide_new_durable_fatal(self):
        self.shadow()
        other = sqlite3.connect(self.path, isolation_level=None)
        try:
            durable = SessionEquityCheckpoint(other).halt(reason="FATAL")
        finally:
            other.close()
        self.assertTrue(durable.halted)
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_TEMP_OBJECTS"):
            self.store.snapshot()
        self.assertEqual(self.persistent_snapshot(), durable)

    def test_shadow_cannot_acknowledge_nondurable_fatal(self):
        before = self.persistent_snapshot()
        self.shadow()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_TEMP_OBJECTS"):
            self.store.halt(reason="FATAL")
        self.assertEqual(self.persistent_snapshot(), before)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM temp.session_equity_halt_events").fetchone(), (0,))
        self.assertFalse(self.db.in_transaction)

    def test_shadow_cannot_accept_nondurable_loss_mark(self):
        before = self.persistent_snapshot()
        self.shadow()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_TEMP_OBJECTS"):
            self.store.observe(session_id=before.session_id, equity=D("98000"),
                               receipt="b" * 64, expected_revision=before.revision,
                               reconciled=True, marks_verified=True)
        self.assertEqual(self.persistent_snapshot(), before)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM temp.session_equity_marks").fetchone(), (0,))

    def test_clean_connection_preserves_one_way_durable_fatal(self):
        durable = self.store.halt(reason="FATAL")
        self.assertTrue(durable.halted)
        self.assertEqual(durable.permanent_veto_reason, "FATAL")
        self.assertEqual(self.persistent_snapshot(), durable)

    def test_clean_bootstrap_and_read_do_not_initialize_temp_database(self):
        self.assertEqual([row[1] for row in self.db.execute("PRAGMA database_list")],
                         ["main"])
        self.store.snapshot()
        self.store.halt(reason="FATAL")
        self.assertEqual([row[1] for row in self.db.execute("PRAGMA database_list")],
                         ["main"])
