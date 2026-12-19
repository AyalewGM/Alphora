"""Opt-in digest contract only; existing provider admission stays restricted."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, provider_checkpoint_digest,
)


class EquityWitnessDigestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "equity.sqlite"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA recursive_triggers=ON")
        self.cp = SessionEquityCheckpoint(self.db)
        self.cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                          proven_new_book=True)
        # Synthetic fixture: capture the independently provisioned schema
        # before any candidate mutations, never during normal admission.
        self.pinned = self.schema()
        self.db.execute("BEGIN IMMEDIATE")

    def schema(self):
        return tuple(self.db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
            "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))

    def digest(self, schema=None):
        return equity_witness_checkpoint_digest(
            self.db, expected_schema=self.pinned if schema is None else schema)

    def test_exact_witness_digest_changes_with_halt_and_survives_restart(self):
        original = self.digest()
        with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
            provider_checkpoint_digest(self.db, expected_schema=self.pinned)
        changed = self.cp._observe_locked(
            session_id="2026-12-07", equity=Decimal("98000"),
            receipt="b" * 64, expected_revision=0)
        self.assertTrue(changed.halted)
        halted_digest = self.digest()
        self.assertNotEqual(original, halted_digest)
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(self.digest(), original)
        self.cp._observe_locked(
            session_id="2026-12-07", equity=Decimal("98000"),
            receipt="b" * 64, expected_revision=0)
        self.db.commit()
        other = sqlite3.connect(self.path, isolation_level=None)
        try:
            for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                           "recursive_triggers=ON"):
                other.execute("PRAGMA " + pragma)
            other.execute("BEGIN IMMEDIATE")
            self.assertEqual(equity_witness_checkpoint_digest(
                other, expected_schema=self.pinned), halted_digest)
            other.rollback()
            self.assertTrue(SessionEquityCheckpoint(other).snapshot().halted)
        finally:
            other.close()

    def test_missing_extra_and_redefined_witness_rejected_even_if_repinned(self):
        for commands in (
            ("DROP TRIGGER session_equity_marks_no_delete",),
            ("CREATE TRIGGER unexpected AFTER INSERT ON session_equity_marks "
             "BEGIN UPDATE session_equity_checkpoint SET halted=0; END",),
            ("DROP TRIGGER session_equity_marks_no_delete",
             "CREATE TRIGGER session_equity_marks_no_delete BEFORE DELETE "
             "ON session_equity_marks BEGIN SELECT 1; END"),
        ):
            with self.subTest(commands=commands):
                for command in commands:
                    self.db.execute(command)
                with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
                    self.digest()
                # Even a caller pinning the modified schema cannot authorize
                # a missing or altered witness family.
                with self.assertRaisesRegex(ValueError, "EQUITY_WITNESSES"):
                    self.digest(self.schema())
                self.db.rollback()
                self.db.execute("BEGIN IMMEDIATE")
                self.digest()

    def test_recursive_trigger_policy_and_replace_witness(self):
        self.cp._observe_locked(
            session_id="2026-12-07", equity=Decimal("98000"),
            receipt="b" * 64, expected_revision=0)
        before = self.digest()
        with self.assertRaisesRegex(sqlite3.IntegrityError,
                                    "IMMUTABLE_SESSION_MARK"):
            self.db.execute(
                "INSERT OR REPLACE INTO session_equity_marks VALUES(?,?,?,?,?)",
                ("2026-12-07", "b" * 64, "100000", 1, 1))
        self.assertEqual(self.digest(), before)
        self.db.execute("PRAGMA recursive_triggers=OFF")
        with self.assertRaisesRegex(ValueError, "recursive_triggers"):
            self.digest()
        self.db.execute("PRAGMA recursive_triggers=ON")
        self.assertEqual(self.digest(), before)
