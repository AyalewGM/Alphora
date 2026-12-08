"""Synthetic status proof with actual isolated equity databases (#42)."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import json
import subprocess
import sys
import tempfile
import unittest

from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_guarded_cutover import stage_guarded_equity_cutover
from alphora.session_equity_migration_proof import (
    GuardedMigrationPlan, migration_reply_bytes,
)
from alphora.session_equity_migration_recovery import (
    inspect_committed_guarded_migration_recovery,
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

    def inspect_committed(self, path=None):
        return inspect_committed_guarded_migration_recovery(
            self.path if path is None else path, pinned_plan=self.plan,
            predecessor_schema=self.v1, successor_schema=self.v2,
            transport=self.status,
            verify_proof=lambda identity, message, proof:
                identity == self.plan.identity.gate_identity_digest and message == proof)

    def test_fresh_committed_observation_rejects_staged_successor(self):
        self.assertEqual(self.inspect_committed(), "PENDING_PREDECESSOR")
        self.db.execute("BEGIN IMMEDIATE")
        self.stage()
        self.status.phase = "CONFIRMED"
        # The old observer sees the uncommitted successor on its own writer.
        self.assertEqual(self.inspect(self.db), "CONFIRMED_SUCCESSOR")
        # The fresh observer cannot acquire the reservation and must fail.
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self.inspect_committed()
        self.db.rollback()
        with self.assertRaisesRegex(ValueError, "CONFIRMED_PREDECESSOR"):
            self.inspect_committed()
        self.status.phase = "PENDING"
        self.db.execute("BEGIN IMMEDIATE")
        self.stage()
        self.db.commit()
        self.db.close()
        self.assertEqual(self.inspect_committed(), "PENDING_SUCCESSOR")
        self.status.phase = "CONFIRMED"
        self.assertEqual(self.inspect_committed(), "CONFIRMED_SUCCESSOR")
        reopened = self.connect(self.path)
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
        # Reservation is released even after observation; no ownership is
        # implied after the call returns.
        reopened.execute("BEGIN IMMEDIATE")
        reopened.rollback()

    def test_fresh_observation_does_not_create_missing_database(self):
        missing = self.path.with_name("missing.sqlite")
        with self.assertRaises(FileNotFoundError):
            self.inspect_committed(missing)
        self.assertFalse(missing.exists())


    def test_hard_death_after_commit_and_lost_confirmation(self):
        # Separate persistent synthetic authority fixture. Its equality proof
        # and SQLite storage are NOT independent authenticated authority.
        # Only characterize recovery after a hard process exit; no admission.
        worker = r"""
import json, os, sqlite3, sys
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity_guarded_cutover import stage_guarded_equity_cutover
from alphora.session_equity_migration_proof import (
    GuardedMigrationPlan, ProofBoundGuardedMigration, migration_reply_bytes,
)
from alphora.session_equity_migration_recovery import (
    inspect_committed_guarded_migration_recovery, migration_status_bytes,
)

path, authority_path, boundary, payload = sys.argv[1:]
data = json.loads(payload)
plan = GuardedMigrationPlan(CombinedCheckpointIdentity(*data["identity"]),
                           *data["plan"])
v1, v2 = (tuple(tuple(row) for row in data[key]) for key in ("v1", "v2"))

class SyntheticAuthority:
    def transition(self, old, new):
        db = sqlite3.connect(authority_path, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("UPDATE status SET phase=? WHERE phase=?", (new, old))
            if cur.rowcount != 1:
                raise RuntimeError("unexpected synthetic authority phase")
            db.commit()
        finally:
            db.close()

    def begin_migration(self, candidate, challenge):
        if candidate != plan:
            raise RuntimeError("unexpected plan")
        self.transition("READY", "PENDING")
        return migration_reply_bytes(candidate, challenge, phase="PENDING")

    def confirm_migration(self, candidate, challenge):
        if candidate != plan:
            raise RuntimeError("unexpected plan")
        self.transition("PENDING", "CONFIRMED")
        # Simulate a committed authority transition with no returned proof.
        os._exit(79)

    def read_migration_status(self, candidate, challenge):
        db = sqlite3.connect(authority_path)
        try:
            phase, = db.execute("SELECT phase FROM status").fetchone()
        finally:
            db.close()
        return phase, migration_status_bytes(candidate, challenge, phase=phase)

def verify(identity, message, proof):
    return identity == plan.identity.gate_identity_digest and message == proof

transport = SyntheticAuthority()
adapter = ProofBoundGuardedMigration(transport, pinned_plan=plan, verify_proof=verify)
adapter.begin()
db = sqlite3.connect(path, isolation_level=None)
try:
    for pragma in ("foreign_keys=ON", "trusted_schema=OFF", "recursive_triggers=ON"):
        db.execute("PRAGMA " + pragma)
    db.execute("BEGIN IMMEDIATE")
    stage_guarded_equity_cutover(
        db, predecessor_schema=v1, predecessor_digest=plan.predecessor_digest,
        successor_schema=v2, successor_digest=plan.successor_digest)
    db.commit()
finally:
    db.close()
if boundary == "before_confirmation":
    os._exit(78)
observed = inspect_committed_guarded_migration_recovery(
    path, pinned_plan=plan, predecessor_schema=v1, successor_schema=v2,
    transport=transport, verify_proof=verify)
if observed != "PENDING_SUCCESSOR":
    raise RuntimeError("unexpected postcommit observation")
# No competing writer in this fixture; this is NOT an operational owner.
adapter.confirm(observed_successor_digest=plan.successor_digest)
raise RuntimeError("confirmation unexpectedly returned")
"""
        payload = json.dumps({
            "identity": self.plan.identity.fields(),
            "plan": [self.plan.operation_id, self.plan.revision,
                     self.plan.predecessor_schema_digest, self.plan.predecessor_digest,
                     self.plan.successor_schema_digest, self.plan.successor_digest],
            "v1": self.v1, "v2": self.v2,
        })
        for boundary, exit_code, phase in (
            ("before_confirmation", 78, "PENDING"),
            ("after_authority_commit", 79, "CONFIRMED"),
        ):
            with self.subTest(boundary=boundary):
                path = self.path.with_name(boundary + ".sqlite")
                authority = self.path.with_name(boundary + "-authority.sqlite")
                copied = sqlite3.connect(path)
                try:
                    self.db.backup(copied)
                finally:
                    copied.close()
                status_db = sqlite3.connect(authority)
                try:
                    status_db.execute("CREATE TABLE status(phase TEXT NOT NULL)")
                    status_db.execute("INSERT INTO status VALUES ('READY')")
                    status_db.commit()
                finally:
                    status_db.close()
                result = subprocess.run(
                    [sys.executable, "-c", worker, str(path), str(authority),
                     boundary, payload], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, exit_code, result.stderr)

                class ReopenedStatus:
                    def read_migration_status(self, plan, challenge):
                        db = sqlite3.connect(authority)
                        try:
                            actual, = db.execute("SELECT phase FROM status").fetchone()
                        finally:
                            db.close()
                        return actual, migration_status_bytes(plan, challenge, phase=actual)

                transport = ReopenedStatus()
                for _ in range(2):
                    self.assertEqual(inspect_committed_guarded_migration_recovery(
                        path, pinned_plan=self.plan, predecessor_schema=self.v1,
                        successor_schema=self.v2, transport=transport,
                        verify_proof=lambda identity, message, proof:
                            identity == self.plan.identity.gate_identity_digest
                            and message == proof), phase + "_SUCCESSOR")
                reopened = self.connect(path)
                self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
                reopened.execute("BEGIN IMMEDIATE")
                try:
                    self.assertEqual(guarded_equity_witness_checkpoint_digest(
                        reopened, expected_schema=self.v2), self.plan.successor_digest)
                finally:
                    reopened.rollback()
