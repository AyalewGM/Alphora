"""Offline CAS tests; no authority authentication or admission permission."""
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity_migration_authority import OfflineMigrationAuthority
from alphora.session_equity_migration_proof import GuardedMigrationPlan


class OfflineMigrationAuthorityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "authority.sqlite"
        self.plan = GuardedMigrationPlan(
            CombinedCheckpointIdentity("a"*64, "b"*64, 1, "c"*64, "d"*64),
            "e"*64, 4, "1"*64, "2"*64, "3"*64, "4"*64)

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=0)
        self.addCleanup(db.close)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def test_exact_cas_restart_replay_and_conflicting_plan(self):
        db = self.connect()
        authority = OfflineMigrationAuthority(db)
        authority.enroll(self.plan)
        authority.advance(self.plan, expected_phase="READY")
        rival = OfflineMigrationAuthority(self.connect())
        rival.verify(self.plan, expected_phase="PENDING")
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            rival.advance(self.plan, expected_phase="READY")
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            rival.advance(replace(self.plan, operation_id="f"*64),
                          expected_phase="PENDING")
        rival.advance(self.plan, expected_phase="PENDING")
        fresh = OfflineMigrationAuthority(self.connect())
        fresh.verify(self.plan, expected_phase="CONFIRMED")
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            fresh.advance(self.plan, expected_phase="PENDING")
        with self.assertRaisesRegex(ValueError, "TERMINAL"):
            fresh.advance(self.plan, expected_phase="CONFIRMED")
        with self.assertRaisesRegex(ValueError, "ALREADY_ENROLLED"):
            fresh.enroll(self.plan)

    def test_writer_exclusion_unsafe_topology_and_durability(self):
        db = self.connect()
        authority = OfflineMigrationAuthority(db)
        authority.enroll(self.plan)
        rival_db = self.connect()
        rival = OfflineMigrationAuthority(rival_db)
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                rival.advance(self.plan, expected_phase="READY")
        finally:
            db.rollback()
        rival_db.execute("PRAGMA synchronous=OFF")
        with self.assertRaisesRegex(ValueError, "DURABILITY"):
            rival.advance(self.plan, expected_phase="READY")
        rival_db.execute("PRAGMA synchronous=FULL")
        rival_db.execute("CREATE TEMP TABLE shadow(x)")
        with self.assertRaisesRegex(ValueError, "TOPOLOGY"):
            rival.advance(self.plan, expected_phase="READY")
        rival_db.execute("DROP TABLE shadow")
        authority.verify(self.plan, expected_phase="READY")
        rival.advance(self.plan, expected_phase="READY")
        authority.verify(self.plan, expected_phase="PENDING")

    def test_restored_predecessor_rejected_with_retained_successor_pin(self):
        db = self.connect()
        authority = OfflineMigrationAuthority(db)
        authority.enroll(self.plan)
        saved = db.execute("SELECT payload FROM migration_authority").fetchone()[0]
        authority.advance(self.plan, expected_phase="READY")
        authority.advance(self.plan, expected_phase="PENDING")
        # Simulate restoring an old payload. The external pin must not roll back.
        db.execute("UPDATE migration_authority SET payload=?", (saved,))
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            authority.verify(self.plan, expected_phase="CONFIRMED")
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            authority.advance(self.plan, expected_phase="PENDING")
