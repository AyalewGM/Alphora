"""Isolated checkpoint provenance retention; not OMS or market authority."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class OpeningSourceRetentionTests(unittest.TestCase):
    def mark(self, store, receipt, equity="105000"):
        state = store.snapshot()
        return store.observe(session_id=state.session_id, equity=D(equity),
                             receipt=receipt * 64, expected_revision=state.revision,
                             reconciled=True, marks_verified=True)

    def seed(self, db, mode):
        self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                         (mode.lower(),))
        store = SessionEquityCheckpoint(db)
        store.bootstrap("2026-12-16", D("100000"), "a" * 64, proven_new_book=True)
        self.mark(store, "b")
        return store

    def args(self, source="d"):
        return dict(previous_session="2026-12-16", next_session="2026-12-17",
                    opening_equity=D("105000"), opening_receipt="c" * 64,
                    expected_revision=1, reconciled=True, zero_pending=True,
                    verified_calendar=True,
                    opening_source_receipt=None if source is None else source * 64)

    def test_source_identity_retained_and_exact_replay_after_restart(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "checkpoint.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    store = self.seed(db, mode)
                    args = self.args()
                    # Exercise the noncommitting primitive as well as public replay.
                    db.execute("BEGIN IMMEDIATE")
                    state = store._rollover_in_transaction(**args)
                    db.execute("COMMIT")
                    self.assertEqual(state.opening_equity, D("105000"))
                    self.assertEqual(db.execute(
                        "SELECT opening_source_receipt FROM session_equity_rollovers"
                    ).fetchone(), ("d" * 64,))
                    latest = self.mark(store, "e", "102900")
                    self.assertTrue(latest.halted)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    store = SessionEquityCheckpoint(db)
                    before = tuple(db.iterdump())
                    self.assertEqual(store.rollover(**args), latest)
                    for source in ("f", None):
                        with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                            store.rollover(**self.args(source))
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_source_reuse_and_downgrade_rejected(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                with closing(sqlite3.connect(Path(directory) / "checkpoint.db",
                                             isolation_level=None)) as db:
                    store = self.seed(db, mode)
                    for source in ("a", "b", "c"):
                        with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_RECEIPT_REUSED"):
                            store.rollover(**self.args(source))
                    store.rollover(**self.args())
                    for receipt in ("a", "b", "c", "d"):
                        with self.assertRaisesRegex(ValueError, "SESSION_MARK_RECEIPT_REUSED"):
                            self.mark(store, receipt)
                    mark = self.mark(store, "e")
                    args = dict(self.args(), previous_session="2026-12-17",
                                next_session="2026-12-18", expected_revision=mark.revision,
                                opening_receipt="f" * 64)
                    before = tuple(db.iterdump())
                    with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_RECEIPT_REUSED"):
                        store.rollover(**args)
                    with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_REQUIRED"):
                        store.rollover(**dict(args, opening_source_receipt=None))
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(store.snapshot(), mark)

    def test_unknown_history_cannot_be_promoted_and_old_schema_fails_closed(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "checkpoint.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    store = self.seed(db, mode)
                    store.rollover(**self.args(None))
                    mark = self.mark(store, "e")
                    args = dict(self.args(), previous_session="2026-12-17",
                                next_session="2026-12-18", expected_revision=mark.revision,
                                opening_receipt="f" * 64)
                    before = tuple(db.iterdump())
                    with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_HISTORY_UNKNOWN"):
                        store.rollover(**args)
                    self.assertEqual(tuple(db.iterdump()), before)
                    # Simulate predecessor schema without the source column; do not migrate.
                    db.execute("ALTER TABLE session_equity_rollovers DROP COLUMN opening_source_receipt")
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    before = tuple(db.iterdump())
                    with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                        SessionEquityCheckpoint(db).snapshot()
                    self.assertEqual(tuple(db.iterdump()), before)
