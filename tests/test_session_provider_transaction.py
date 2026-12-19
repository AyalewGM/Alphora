"""Offline provider transaction tests, no runtime or authority credentials."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_authority_checkpoint_admission import (
    CheckpointGuardedProviderStore, CheckpointTicket,
)
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_provider_transaction import SQLiteCheckpointProviderStore


class ProviderTransactionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "provider.sqlite"
        db = sqlite3.connect(self.path)
        try:
            db.executescript("""
                CREATE TABLE parent (id INTEGER PRIMARY KEY);
                CREATE TABLE provider (
                    id INTEGER PRIMARY KEY REFERENCES parent(id),
                    halted INTEGER NOT NULL CHECK(halted IN (0,1)));
                INSERT INTO parent VALUES(1);
                INSERT INTO provider VALUES(1,0);
            """)
            self.schema = tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        finally:
            db.close()
        self.store = SQLiteCheckpointProviderStore(
            self.path, expected_schema=self.schema)

    def digest(self):
        with self.store.transaction() as tx:
            return tx.checkpoint_digest()

    def test_guarded_provider_commits_before_confirmation_and_revokes_handle(self):
        before = self.digest()
        case = self

        class Gate:
            def begin_checkpoint(self, authority_id):
                return CheckpointTicket("a" * 64, 0, before)

            def confirm_checkpoint(self, authority_id, claim, successor):
                case.assertEqual(case.digest(), successor)
                case.assertNotEqual(successor, before)
                return True

        guarded = CheckpointGuardedProviderStore(
            self.store, Gate(), authority_id="b" * 64)
        with guarded.transaction() as tx:
            tx.execute("UPDATE provider SET halted=? WHERE id=?", (1, 1))
            self.assertEqual(tx.execute("SELECT halted FROM provider"), ((1,),))
        with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
            tx.execute("SELECT halted FROM provider")
        self.assertNotEqual(self.digest(), before)

    def test_forbidden_statements_poison_even_when_caught(self):
        before = self.digest()
        for sql in (
            "PRAGMA ignore_check_constraints=ON",
            "PRAGMA defer_foreign_keys=ON",
            "PRAGMA writable_schema=ON",
            "PRAGMA foreign_keys=OFF",
            "PRAGMA trusted_schema=ON",
            "COMMIT", "ROLLBACK", "SAVEPOINT bypass",
            "CREATE TABLE bypass (id INTEGER)",
            "ATTACH DATABASE ':memory:' AS bypass",
        ):
            with self.subTest(sql=sql):
                with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
                    with self.store.transaction() as tx:
                        tx.execute("UPDATE provider SET halted=1")
                        with self.assertRaises(sqlite3.DatabaseError):
                            tx.execute(sql)
                        with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
                            tx.execute("UPDATE provider SET halted=0")
                self.assertEqual(self.digest(), before)

    def test_implicit_rollback_cannot_escape_to_autocommit(self):
        before = self.digest()
        with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
            with self.store.transaction() as tx:
                tx.execute("UPDATE provider SET halted=1")
                with self.assertRaises(sqlite3.IntegrityError):
                    tx.execute("UPDATE OR ROLLBACK provider SET halted=2")
                with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
                    tx.execute("UPDATE provider SET halted=1")
        self.assertEqual(self.digest(), before)

    def test_reject_corrupt_committed_rows_and_missing_database(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE provider SET halted=2")
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError, "INTEGRITY"):
            self.digest()
        db = sqlite3.connect(self.path)
        try:
            db.execute("UPDATE provider SET halted=0")
            db.execute("DELETE FROM parent")
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError, "INTEGRITY"):
            self.digest()
        missing = self.path.with_name("missing.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            with SQLiteCheckpointProviderStore(
                    missing, expected_schema=self.schema).transaction():
                self.fail("missing database admitted")
        self.assertFalse(missing.exists())

    def test_exact_pinned_equity_trigger_schema_remains_ineligible(self):
        # Characterize the current composition boundary, not a desired
        # permanent limitation. The provider's v1 schema policy excludes
        # triggers even when every definition is pinned exactly. Never
        # drop the equity checkpoint's immutable witnesses to admit it.
        path = self.path.with_name("equity.sqlite")
        db = sqlite3.connect(path)
        try:
            checkpoint = SessionEquityCheckpoint(db)
            checkpoint.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                 proven_new_book=True)
            checkpoint.observe(session_id="2026-12-07",
                               equity=Decimal("98000"), receipt="b" * 64,
                               expected_revision=0, reconciled=True,
                               marks_verified=True)
            self.assertTrue(checkpoint.snapshot().halted)
            pinned = tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
            self.assertTrue(any(row[0] == "trigger" for row in pinned))
            before = tuple(db.iterdump())
        finally:
            db.close()

        store = SQLiteCheckpointProviderStore(path, expected_schema=pinned)
        with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
            with store.transaction():
                self.fail("trigger-bearing checkpoint unexpectedly admitted")

        reopened = sqlite3.connect(path)
        try:
            self.assertEqual(tuple(reopened.iterdump()), before)
            state = SessionEquityCheckpoint(reopened).snapshot()
            self.assertTrue(state.halted)
            self.assertEqual(state.opening_equity, Decimal("100000"))
            self.assertEqual(state.last_equity, Decimal("98000"))
            self.assertEqual(state.revision, 1)
        finally:
            reopened.close()
