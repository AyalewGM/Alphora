"""Synthetic status proof with actual isolated equity databases (#42)."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_guarded_cutover import stage_guarded_equity_cutover
from alphora.session_equity_migration_proof import (
    GuardedMigrationPlan, migration_reply_bytes,
)
from alphora.session_equity_migration_recovery import (
    inspect_guarded_migration_recovery, migration_schema_digest,
    migration_status_bytes,
)
from alphora.session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)


class Status:
    """Equality proof fixture, not independent durable authority."""
    phase = "PENDING"
    wrong_domain = False

    def read_migration_status(self, plan, challenge):
        encode = migration_reply_bytes if self.wrong_domain else migration_status_bytes
        return self.phase, encode(plan, challenge, phase=self.phase)


class MigrationRecoveryTests(unittest.TestCase):
    def connect(self, path):
        db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(db.close)
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        return db

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "old.sqlite"
        self.db = self.connect(self.path)
        new = self.connect(Path(folder.name) / "new.sqlite")
        for db, guarded in ((self.db, False), (new, True)):
            checkpoint = SessionEquityCheckpoint(db)
            checkpoint.bootstrap("2026-12-07", Decimal("100000"), "a"*64,
                                 proven_new_book=True, guarded_schema=guarded)
            checkpoint.observe(session_id="2026-12-07", equity=Decimal("98000"),
                               receipt="b"*64, expected_revision=0,
                               reconciled=True, marks_verified=True)
        def schema(db):
            return tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        self.v1, self.v2 = schema(self.db), schema(new)
        self.db.execute("BEGIN IMMEDIATE")
        old_digest = equity_witness_checkpoint_digest(self.db, expected_schema=self.v1)
        self.db.rollback()
        new.execute("BEGIN IMMEDIATE")
        new_digest = guarded_equity_witness_checkpoint_digest(new, expected_schema=self.v2)
        new.rollback()
        ident = CombinedCheckpointIdentity("a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.plan = GuardedMigrationPlan(
            ident, "e"*64, 4, migration_schema_digest(self.v1), old_digest,
            migration_schema_digest(self.v2), new_digest)
        self.status = Status()

    def inspect(self, db, plan=None):
        return inspect_guarded_migration_recovery(
            db, pinned_plan=self.plan if plan is None else plan,
            predecessor_schema=self.v1, successor_schema=self.v2,
            transport=self.status,
            verify_proof=lambda identity, message, proof:
                identity == self.plan.identity.gate_identity_digest and message == proof)

    def stage(self):
        stage_guarded_equity_cutover(
            self.db, predecessor_schema=self.v1,
            predecessor_digest=self.plan.predecessor_digest,
            successor_schema=self.v2, successor_digest=self.plan.successor_digest)

    def test_pending_rollback_and_committed_successor_cold_reopen(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(self.inspect(self.db), "PENDING_PREDECESSOR")
        self.stage()
        # A staged successor is NOT proof of a durable commit.
        self.assertEqual(self.inspect(self.db), "PENDING_SUCCESSOR")
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(self.inspect(self.db), "PENDING_PREDECESSOR")
        self.stage()
        self.db.commit()
        self.db.close()
        reopened = self.connect(self.path)
        reopened.execute("BEGIN IMMEDIATE")
        before = tuple(reopened.iterdump())
        self.assertEqual(self.inspect(reopened), "PENDING_SUCCESSOR")
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
        self.status.phase = "CONFIRMED"
        self.assertEqual(self.inspect(reopened), "CONFIRMED_SUCCESSOR")
        self.assertEqual(tuple(reopened.iterdump()), before)
        reopened.rollback()

    def test_reject_confirmed_legacy_wrong_domain_pins_and_state(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.status.phase = "CONFIRMED"
        with self.assertRaisesRegex(ValueError, "CONFIRMED_PREDECESSOR"):
            self.inspect(self.db)
        self.status.phase = "PENDING"
        self.status.wrong_domain = True
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            self.inspect(self.db)
        self.status.wrong_domain = False
        with self.assertRaisesRegex(ValueError, "SCHEMA_PIN"):
            self.inspect(self.db, replace(self.plan, predecessor_schema_digest="0"*64))
        with self.assertRaisesRegex(ValueError, "STATE_MISMATCH"):
            self.inspect(self.db, replace(self.plan, predecessor_digest="0"*64))
        self.db.rollback()
