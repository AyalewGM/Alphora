"""Fresh guarded schema: prevention, legacy separation, and digest pin (#42)."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)


class GuardedEquitySchemaTests(unittest.TestCase):
    def open_db(self, path):
        db = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA recursive_triggers=ON")
        return db

    def schema(self, db):
        return tuple(db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
            "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))

    def test_guarded_fresh_singleton_rejects_mutation_and_preserves_halt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "equity.sqlite"
            db = self.open_db(path)
            cp = SessionEquityCheckpoint(db)
            initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                   proven_new_book=True, guarded_schema=True)
            mark = cp.observe(session_id=initial.session_id, equity=Decimal("105000"),
                              receipt="b" * 64, expected_revision=0,
                              reconciled=True, marks_verified=True)
            # Legitimate standalone rollover remains supported; enrolled
            # books are still subject to the existing common-owner veto.
            rolled = cp.rollover(previous_session=initial.session_id,
                                 next_session="2026-12-08",
                                 opening_equity=Decimal("105000"),
                                 opening_receipt="c" * 64,
                                 expected_revision=mark.revision,
                                 reconciled=True, zero_pending=True,
                                 verified_calendar=True)
            halted = cp.observe(session_id=rolled.session_id, equity=Decimal("102000"),
                                receipt="d" * 64, expected_revision=rolled.revision,
                                reconciled=True, marks_verified=True)
            self.assertTrue(halted.halted)
            before = tuple(db.iterdump())
            pinned = self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            digest = guarded_equity_witness_checkpoint_digest(db, expected_schema=pinned)
            with self.assertRaisesRegex(ValueError, "EQUITY_WITNESSES"):
                equity_witness_checkpoint_digest(db, expected_schema=pinned)
            db.rollback()
            for recursive in (0, 1):
                db.execute("PRAGMA recursive_triggers=" + str(recursive))
                db.execute("BEGIN IMMEDIATE")
                try:
                    for sql, error in (
                        ("INSERT OR REPLACE INTO session_equity_checkpoint "
                         "SELECT id,session_id,opening_equity,last_equity,opening_receipt,"
                         "last_mark_receipt,revision,observations,0,policy_json,policy_receipt "
                         "FROM session_equity_checkpoint", "IMMUTABLE_CHECKPOINT_SINGLETON"),
                        ("INSERT INTO session_equity_checkpoint "
                         "SELECT * FROM session_equity_checkpoint WHERE id=1 "
                         "ON CONFLICT(id) DO UPDATE SET halted=0",
                         "IMMUTABLE_CHECKPOINT_SINGLETON"),
                        ("DELETE FROM session_equity_checkpoint",
                         "IMMUTABLE_CHECKPOINT_SINGLETON"),
                        ("UPDATE session_equity_checkpoint SET halted=0",
                         "PERSISTED_SAFETY_HALT"),
                        ("UPDATE session_equity_checkpoint SET policy_json='{}'",
                         "IMMUTABLE_SESSION_POLICY"),
                    ):
                        with self.subTest(recursive=recursive, sql=sql):
                            with self.assertRaisesRegex(sqlite3.IntegrityError, error):
                                db.execute(sql)
                            self.assertTrue(db.in_transaction)
                            self.assertEqual(tuple(db.iterdump()), before)
                            self.assertEqual(cp.snapshot(), halted)
                finally:
                    db.rollback()
            other = self.open_db(path)
            other.execute("BEGIN IMMEDIATE")
            self.assertEqual(guarded_equity_witness_checkpoint_digest(
                other, expected_schema=pinned), digest)
            other.rollback()
            self.assertEqual(SessionEquityCheckpoint(other).snapshot(), halted)
            other.close()
            db.close()

    def test_legacy_and_tampered_guarded_schema_cannot_be_repinned_as_v2(self):
        with tempfile.TemporaryDirectory() as directory:
            for guarded in (False, True):
                db = self.open_db(Path(directory) / ("guarded.sqlite" if guarded else "legacy.sqlite"))
                cp = SessionEquityCheckpoint(db)
                cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                             proven_new_book=True, guarded_schema=guarded)
                before = tuple(db.iterdump())
                with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_EXISTS"):
                    cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                 proven_new_book=True, guarded_schema=True)
                self.assertEqual(tuple(db.iterdump()), before)
                db.execute("BEGIN IMMEDIATE")
                try:
                    if guarded:
                        db.execute("DROP TRIGGER session_equity_checkpoint_no_unhalt")
                    with self.assertRaisesRegex(ValueError, "EQUITY_WITNESSES"):
                        guarded_equity_witness_checkpoint_digest(
                            db, expected_schema=self.schema(db))
                finally:
                    db.rollback()
                self.assertEqual(tuple(db.iterdump()), before)
                db.close()
