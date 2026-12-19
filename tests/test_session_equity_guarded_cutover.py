"""Rollback-only guarded schema rehearsal; no operational authority (#42)."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import json
import subprocess
import sys
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_guarded_cutover import (
    rehearse_guarded_equity_cutover, stage_guarded_equity_cutover,
)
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


    def test_staged_exact_cutover_commit_and_hard_exit_recovery(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "legacy.sqlite"
        old = self.open_db(path, False)
        new = self.open_db(Path(folder.name) / "guarded.sqlite", True)
        v1, v2 = self.schema(old), self.schema(new)
        new.execute("BEGIN IMMEDIATE")
        target = guarded_equity_witness_checkpoint_digest(new, expected_schema=v2)
        new.rollback()
        before = tuple(old.iterdump())
        old.execute("BEGIN IMMEDIATE")
        digest = equity_witness_checkpoint_digest(old, expected_schema=v1)
        old.rollback()
        old.close()
        args = dict(predecessor_schema=v1, predecessor_digest=digest,
                    successor_schema=v2, successor_digest=target)
        # A child stages actual DDL then dies without cleanup or commit.
        child = r"""
import json, os, sqlite3, sys
from alphora.session_equity_guarded_cutover import stage_guarded_equity_cutover
db = sqlite3.connect(sys.argv[1], isolation_level=None)
for pragma in ("foreign_keys=ON", "trusted_schema=OFF", "recursive_triggers=ON"):
    db.execute("PRAGMA " + pragma)
args = json.loads(sys.argv[2])
for key in ("predecessor_schema", "successor_schema"):
    args[key] = tuple(tuple(row) for row in args[key])
db.execute("BEGIN IMMEDIATE")
stage_guarded_equity_cutover(db, **args)
os._exit(77)
"""
        result = subprocess.run([sys.executable, "-c", child, str(path),
                                 json.dumps(args)], capture_output=True,
                                timeout=30)
        self.assertEqual(result.returncode, 77, result.stderr.decode())
        db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(db.close)
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        self.assertEqual(tuple(db.iterdump()), before)
        db.execute("BEGIN IMMEDIATE")
        self.assertEqual(equity_witness_checkpoint_digest(
            db, expected_schema=v1), digest)
        # Wrong target leaves the caller obligated to roll back the whole tx.
        with self.assertRaisesRegex(ValueError, "SUCCESSOR_DIGEST_MISMATCH"):
            stage_guarded_equity_cutover(db, **dict(args, successor_digest="0"*64))
        self.assertTrue(db.in_transaction)
        db.rollback()
        self.assertEqual(tuple(db.iterdump()), before)
        db.execute("BEGIN IMMEDIATE")
        self.assertEqual(stage_guarded_equity_cutover(db, **args), target)
        self.assertTrue(db.in_transaction)
        # Explicit test-owned commit on the isolated fixture only.
        db.commit()
        db.close()
        reopened = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(reopened.close)
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            reopened.execute("PRAGMA " + pragma)
        reopened.execute("BEGIN IMMEDIATE")
        self.assertEqual(guarded_equity_witness_checkpoint_digest(
            reopened, expected_schema=v2), target)
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
        with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
            stage_guarded_equity_cutover(reopened, **args)
        reopened.rollback()

    def test_cutover_rejects_weak_journal_or_sync_before_any_ddl(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        old = self.open_db(Path(folder.name) / "legacy.sqlite", False)
        new = self.open_db(Path(folder.name) / "guarded.sqlite", True)
        v1, v2 = self.schema(old), self.schema(new)
        old.execute("BEGIN IMMEDIATE")
        digest = equity_witness_checkpoint_digest(old, expected_schema=v1)
        old.rollback()
        new.execute("BEGIN IMMEDIATE")
        target = guarded_equity_witness_checkpoint_digest(new, expected_schema=v2)
        new.rollback()
        args = dict(predecessor_schema=v1, predecessor_digest=digest,
                    successor_schema=v2)
        before = tuple(old.iterdump())
        for mode, sync in (("delete", "OFF"), ("wal", "NORMAL"),
                           ("memory", "FULL"), ("off", "FULL")):
            with self.subTest(mode=mode, sync=sync):
                old.execute("PRAGMA journal_mode=" + mode)
                old.execute("PRAGMA synchronous=" + sync)
                for operation, kwargs in (
                    (rehearse_guarded_equity_cutover, args),
                    (stage_guarded_equity_cutover, dict(args, successor_digest=target)),
                ):
                    old.execute("BEGIN IMMEDIATE")
                    statements = []
                    old.set_trace_callback(statements.append)
                    try:
                        with self.assertRaisesRegex(ValueError, "CUTOVER_DURABILITY"):
                            operation(old, **kwargs)
                        self.assertTrue(old.in_transaction)
                        self.assertFalse(any(s.lstrip().upper().startswith("CREATE TRIGGER")
                                             for s in statements))
                        self.assertEqual(tuple(old.iterdump()), before)
                    finally:
                        old.set_trace_callback(None)
                        old.rollback()
                old.execute("PRAGMA journal_mode=DELETE")
                old.execute("PRAGMA synchronous=FULL")
                self.assertEqual(tuple(old.iterdump()), before)
        old.close()
        reopened = sqlite3.connect(Path(folder.name) / "legacy.sqlite", isolation_level=None)
        self.addCleanup(reopened.close)
        self.assertEqual(tuple(reopened.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
