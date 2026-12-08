"""Rollback-only guarded schema rehearsal; no operational authority (#42)."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_guarded_cutover import rehearse_guarded_equity_cutover
from alphora.session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)


class GuardedCutoverTests(unittest.TestCase):
    def open_db(self, path, guarded):
        db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(db.close)
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        checkpoint = SessionEquityCheckpoint(db)
        checkpoint.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                             proven_new_book=True, guarded_schema=guarded)
        checkpoint.observe(session_id="2026-12-07", equity=Decimal("98000"),
                           receipt="b" * 64, expected_revision=0,
                           reconciled=True, marks_verified=True)
        checkpoint.observe(session_id="2026-12-07", equity=Decimal("105000"),
                           receipt="c" * 64, expected_revision=1,
                           reconciled=True, marks_verified=True)
        return db

    def schema(self, db):
        return tuple(db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
            "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))

    def test_rehearsal_matches_independently_provisioned_v2_and_rolls_back(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        old_path = Path(folder.name) / "legacy.sqlite"
        old = self.open_db(old_path, False)
        new = self.open_db(Path(folder.name) / "guarded.sqlite", True)
        v1, v2 = self.schema(old), self.schema(new)
        new.execute("BEGIN IMMEDIATE")
        target = guarded_equity_witness_checkpoint_digest(new, expected_schema=v2)
        new.rollback()
        before = tuple(old.iterdump())
        old.execute("BEGIN IMMEDIATE")
        digest = equity_witness_checkpoint_digest(old, expected_schema=v1)
        args = dict(predecessor_schema=v1, predecessor_digest=digest,
                    successor_schema=v2)
        for _ in range(2):
            self.assertEqual(rehearse_guarded_equity_cutover(old, **args), target)
            self.assertTrue(old.in_transaction)
            self.assertEqual(tuple(old.iterdump()), before)
            self.assertTrue(SessionEquityCheckpoint(old).snapshot().halted)
        old.rollback()
        old.close()
        reopened = sqlite3.connect(old_path, isolation_level=None)
        self.addCleanup(reopened.close)
        self.assertEqual(tuple(reopened.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)

    def test_rehearsal_rejects_stale_digest_and_wrong_successor_pin(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        old = self.open_db(Path(folder.name) / "legacy.sqlite", False)
        new = self.open_db(Path(folder.name) / "guarded.sqlite", True)
        v1, v2 = self.schema(old), self.schema(new)
        before = tuple(old.iterdump())
        old.execute("BEGIN IMMEDIATE")
        digest = equity_witness_checkpoint_digest(old, expected_schema=v1)
        for pin, expected_digest, error in (
            (v2, "0" * 64, "PREDECESSOR_MISMATCH"),
            (v1, digest, "SUCCESSOR_SCHEMA_MISMATCH"),
            (v2[:-1], digest, "SUCCESSOR_SCHEMA_MISMATCH"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    rehearse_guarded_equity_cutover(
                        old, predecessor_schema=v1, predecessor_digest=expected_digest,
                        successor_schema=pin)
                self.assertTrue(old.in_transaction)
                self.assertEqual(tuple(old.iterdump()), before)
        old.rollback()
