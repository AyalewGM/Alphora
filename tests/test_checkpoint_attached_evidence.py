"""Reject cross-database checkpoint evidence; synthetic paper-only tests."""
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from alphora.session_equity import SessionEquityCheckpoint


class CheckpointAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "checkpoint.sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.store = SessionEquityCheckpoint(self.db)

    def bootstrap(self):
        return self.store.bootstrap("2026-11-02", D("100000"), "a" * 64,
                                    proven_new_book=True)

    def attach(self):
        self.db.execute("ATTACH DATABASE ? AS evidence",
                        (str(Path(self.tmp.name) / "evidence.sqlite"),))

    def rows(self, schema):
        return tuple(self.db.execute(
            f"SELECT type,name,sql FROM {schema}.sqlite_master ORDER BY name"))

    def test_missing_main_marks_cannot_accept_attached_loss_evidence(self):
        before = self.bootstrap()
        self.attach()
        ddl = self.db.execute(
            "SELECT sql FROM main.sqlite_master WHERE name='session_equity_marks'"
        ).fetchone()[0]
        self.db.execute(ddl.replace("CREATE TABLE session_equity_marks",
                                    "CREATE TABLE evidence.session_equity_marks", 1))
        self.db.execute("DROP TABLE main.session_equity_marks")
        main_before = self.db.execute(
            "SELECT * FROM main.session_equity_checkpoint").fetchall()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
            self.store.snapshot()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
            self.store.observe(session_id=before.session_id, equity=D("98000"),
                               receipt="b" * 64, expected_revision=before.revision,
                               reconciled=True, marks_verified=True)
        self.assertEqual(self.db.execute(
            "SELECT * FROM main.session_equity_checkpoint").fetchall(), main_before)
        self.assertEqual(self.db.execute(
            "SELECT * FROM evidence.session_equity_marks").fetchall(), [])
        self.assertEqual(self.db.execute(
            "SELECT * FROM main.session_equity_halt_events").fetchall(), [])
        self.assertFalse(self.db.in_transaction)
        other = sqlite3.connect(self.path, isolation_level=None)
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                SessionEquityCheckpoint(other).snapshot()
        finally:
            other.close()

    def test_attached_connection_cannot_acknowledge_fatal(self):
        before = self.bootstrap()
        self.attach()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
            self.store.halt(reason="FATAL")
        self.db.execute("DETACH DATABASE evidence")
        self.assertEqual(self.store.snapshot(), before)
        durable = self.store.halt(reason="FATAL")
        self.assertTrue(durable.halted)
        other = sqlite3.connect(self.path, isolation_level=None)
        try:
            self.assertEqual(SessionEquityCheckpoint(other).snapshot(), durable)
        finally:
            other.close()

    def test_bootstrap_refuses_attachment_without_creating_schema(self):
        self.attach()
        before = (self.rows("main"), self.rows("evidence"))
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
            self.bootstrap()
        self.assertEqual((self.rows("main"), self.rows("evidence")), before)
        self.assertFalse(self.db.in_transaction)

    def test_maintenance_refuses_attachment_before_reading_evidence(self):
        before = self.bootstrap()
        self.attach()
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
            self.store.migrate_halt_schema()
        self.db.execute("DETACH DATABASE evidence")
        self.assertEqual(self.store.snapshot(), before)

    def test_owner_transaction_rejection_preserves_outer_transaction(self):
        before = self.bootstrap()
        self.attach()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_ATTACHED_DATABASE"):
                self.store._snapshot_in_transaction()
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.execute("ROLLBACK")
        self.db.execute("DETACH DATABASE evidence")
        self.assertEqual(self.store.snapshot(), before)
