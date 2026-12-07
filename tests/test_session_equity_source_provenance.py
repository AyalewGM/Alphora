"""Inert checkpoint-level source provenance regressions ported from #113.
No authority-layer or operational rollover acceptance is implied.
"""
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from alphora.session_equity import SessionEquityCheckpoint


class OpeningSourcePersistenceTests(unittest.TestCase):
    """Inert file-backed provenance transition; no operational activation."""

    def test_source_persistence_rollback_retry_and_cross_session_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                before = SessionEquityCheckpoint(db).snapshot()
                args = dict(previous_session="2026-11-02", next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt="3"*64,
                            opening_source_receipt="4"*64, expected_revision=1,
                            reconciled=True, zero_pending=True, verified_calendar=True)
                db.execute("BEGIN IMMEDIATE")
                store.rollover(**args)
                tentative = SessionEquityCheckpoint(db).snapshot()
                self.assertNotEqual(tentative, before)
                db.execute("ROLLBACK")
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), before)
                store.rollover(**args)
                opened = SessionEquityCheckpoint(db).snapshot()
                self.assertEqual(opened, tentative)
                db.close()
                db = sqlite3.connect(path, isolation_level=None)
                store = SessionEquityCheckpoint(db)
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), opened)
                self.assertEqual(db.execute(
                    "SELECT opening_receipt,opening_source_receipt "
                    "FROM session_equity_rollovers").fetchone(), ("3"*64, "4"*64))
                changes = db.total_changes
                self.assertEqual(store.rollover(**args), opened)
                for source in (None, "5"*64):
                    with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                        store.rollover(**dict(args, opening_source_receipt=source))
                self.assertEqual(db.total_changes, changes)
                store.observe(session_id="2026-11-03", equity=D("105000"),
                              receipt="6"*64, expected_revision=2,
                              reconciled=True, marks_verified=True)
                second = dict(args, previous_session="2026-11-03",
                              next_session="2026-11-04", expected_revision=3,
                              opening_receipt="7"*64)
                before_second = SessionEquityCheckpoint(db).snapshot()
                for source, error in (("4"*64, "ROLLOVER_SOURCE_RECEIPT_REUSED"),
                                      (None, "ROLLOVER_SOURCE_REQUIRED")):
                    with self.assertRaisesRegex(ValueError, error):
                        store.rollover(**dict(second, opening_source_receipt=source))
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), before_second)
                next_state = store.rollover(**dict(second, opening_source_receipt="8"*64))
                self.assertEqual(next_state.opening_equity, D("105000"))
                self.assertTrue(store.observe(
                    session_id=next_state.session_id, equity=D("102900"),
                    receipt="9"*64, expected_revision=next_state.revision,
                    reconciled=True, marks_verified=True).halted)
            finally:
                db.close()

    def test_direct_observation_rejects_retained_provenance_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "direct.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                               opening_equity=D("105000"), opening_receipt="3"*64,
                               opening_source_receipt="4"*64, expected_revision=1,
                               reconciled=True, zero_pending=True, verified_calendar=True)
                db.close()
                db = sqlite3.connect(path, isolation_level=None)
                store = SessionEquityCheckpoint(db)
                before = SessionEquityCheckpoint(db).snapshot()
                changes = db.total_changes
                dump = tuple(db.iterdump())
                args = dict(session_id="2026-11-03", equity=D("105000"),
                            expected_revision=2, reconciled=True, marks_verified=True)
                for receipt in ("1"*64, "2"*64, "3"*64, "4"*64):
                    with self.subTest(receipt=receipt):
                        with self.assertRaisesRegex(ValueError, "HISTORICAL_SESSION_MARK_RECEIPT"):
                            store.observe(**args, receipt=receipt)
                        self.assertEqual(SessionEquityCheckpoint(db).snapshot(), before)
                        self.assertEqual(db.total_changes, changes)
                        self.assertEqual(tuple(db.iterdump()), dump)
                        self.assertFalse(db.in_transaction)
                fresh = dict(args, equity=D("102900"), receipt="5"*64)
                state = store.observe(**fresh)
                self.assertTrue(state.halted)
                changes = db.total_changes
                self.assertEqual(store.observe(**fresh), state)
                self.assertEqual(db.total_changes, changes)
                with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_MARK_REPLAY"):
                    store.observe(**dict(fresh, equity=D("105000")))
                self.assertEqual(store.snapshot(), state)
            finally:
                db.close()

    def test_source_aware_history_rejects_multi_transition_corruption(self):
        # Change only a receipt or provenance flag; preserve the financial
        # amounts, ordinal and revision chain and restore the real trigger.
        # This models local record corruption, not protection against a
        # complete database replacement or an authenticated source forgery.
        mutations = (
            ("prior raw source reused", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("4"*64,)),
            ("prior derived receipt reused", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("3"*64,)),
            ("prior mark reused as source", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("5"*64,)),
            ("known source downgrade", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=NULL WHERE ordinal=2", ()),
            ("unknown source promotion", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=NULL WHERE ordinal=1", ()),
            ("historical non-final mark collision", "marks",
             "UPDATE session_equity_marks SET receipt=? WHERE session_id=? AND observation_number=1",
             ("4"*64, "2026-11-03")),
            ("active non-final mark collision", "marks",
             "UPDATE session_equity_marks SET receipt=? WHERE session_id=? AND observation_number=1",
             ("4"*64, "2026-11-04")),
        )
        with tempfile.TemporaryDirectory() as directory:
            baseline = sqlite3.connect(":memory:", isolation_level=None)
            try:
                store = SessionEquityCheckpoint(baseline)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)

                def mark(amount, receipt):
                    state = store.snapshot()
                    return store.observe(
                        session_id=state.session_id, equity=D(amount),
                        receipt=receipt*64, expected_revision=state.revision,
                        reconciled=True, marks_verified=True)

                def roll(next_session, amount, derived, source):
                    state = store.snapshot()
                    return store.rollover(
                        previous_session=state.session_id, next_session=next_session,
                        opening_equity=D(amount), opening_receipt=derived*64,
                        opening_source_receipt=source*64,
                        expected_revision=state.revision, reconciled=True,
                        zero_pending=True, verified_calendar=True)

                mark("105000", "2")
                roll("2026-11-03", "105000", "3", "4")
                mark("105500", "5")
                mark("106000", "6")
                roll("2026-11-04", "106000", "7", "8")
                mark("105500", "9")
                mark("105000", "a")
                healthy = SessionEquityCheckpoint(baseline).snapshot()
                self.assertEqual(healthy.revision, 7)
                self.assertEqual(healthy.opening_equity, D("106000"))
                self.assertFalse(healthy.halted)
                for index, (label, table, sql, params) in enumerate(mutations):
                    with self.subTest(corruption=label):
                        path = Path(directory) / f"corrupt-{index}.sqlite"
                        with sqlite3.connect(path, isolation_level=None) as writer:
                            baseline.backup(writer)
                            self.assertEqual(SessionEquityCheckpoint(writer).snapshot(), healthy)
                            trigger = f"session_equity_{table}_no_update"
                            trigger_sql = writer.execute(
                                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                                (trigger,)).fetchone()[0]
                            writer.execute("BEGIN IMMEDIATE")
                            writer.execute(f"DROP TRIGGER {trigger}")
                            self.assertEqual(writer.execute(sql, params).rowcount, 1)
                            writer.execute(trigger_sql)
                            writer.execute("COMMIT")
                        writer.close()
                        reopened = sqlite3.connect(path, isolation_level=None)
                        try:
                            changes = reopened.total_changes
                            dump = tuple(reopened.iterdump())
                            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                                SessionEquityCheckpoint(reopened).snapshot()
                            self.assertEqual(reopened.total_changes, changes)
                            self.assertEqual(tuple(reopened.iterdump()), dump)
                            self.assertFalse(reopened.in_transaction)
                        finally:
                            reopened.close()
                self.assertEqual(SessionEquityCheckpoint(baseline).snapshot(), healthy)
            finally:
                baseline.close()

    def test_unknown_prior_source_cannot_be_promoted(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        store = SessionEquityCheckpoint(db)
        store.bootstrap("2026-11-02", D("100000"), "1"*64, proven_new_book=True)
        store.observe(session_id="2026-11-02", equity=D("105000"),
                      receipt="2"*64, expected_revision=0,
                      reconciled=True, marks_verified=True)
        store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                       opening_equity=D("105000"), opening_receipt="3"*64,
                       expected_revision=1, reconciled=True, zero_pending=True,
                       verified_calendar=True)
        prior = store.observe(session_id="2026-11-03", equity=D("105000"),
                              receipt="4"*64, expected_revision=2,
                              reconciled=True, marks_verified=True)
        with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_HISTORY_UNKNOWN"):
            store.rollover(previous_session="2026-11-03", next_session="2026-11-04",
                           opening_equity=D("105000"), opening_receipt="5"*64,
                           opening_source_receipt="6"*64, expected_revision=3,
                           reconciled=True, zero_pending=True, verified_calendar=True)
        self.assertEqual(store.snapshot(), prior)

    def test_pre_source_schema_refuses_read_and_mutation_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                db.execute("ALTER TABLE session_equity_rollovers "
                           "DROP COLUMN opening_source_receipt")
            finally:
                db.close()
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                before = tuple(db.iterdump())
                changes = db.total_changes
                operations = (
                    store.snapshot,
                    store.halt,
                    lambda: store.observe(
                        session_id="2026-11-02", equity=D("102900"),
                        receipt="3"*64, expected_revision=1,
                        reconciled=True, marks_verified=True),
                    lambda: store.rollover(
                        previous_session="2026-11-02", next_session="2026-11-03",
                        opening_equity=D("105000"), opening_receipt="3"*64,
                        opening_source_receipt="4"*64, expected_revision=1,
                        reconciled=True, zero_pending=True, verified_calendar=True),
                )
                for operation in operations:
                    with self.subTest(operation=operation):
                        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                            operation()
                        self.assertEqual(tuple(db.iterdump()), before)
                        self.assertEqual(db.total_changes, changes)
                        self.assertFalse(db.in_transaction)
            finally:
                db.close()
