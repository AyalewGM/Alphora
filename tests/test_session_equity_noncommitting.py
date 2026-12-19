"""Characterize noncommitting equity steps for a future common owner (#42).

No operational admission, broker, or rollover is enabled.
"""
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class NoncommittingEquityStepTests(unittest.TestCase):
    def test_owner_controls_observation_and_halt_commit_or_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "equity.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(db.close)
            cp = SessionEquityCheckpoint(db)
            initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                   proven_new_book=True)
            args = dict(session_id=initial.session_id, equity=Decimal("98000"),
                        receipt="b" * 64, expected_revision=0)
            before = tuple(db.iterdump())
            with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
                cp._observe_locked(**args)
            with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
                cp._halt_locked()
            self.assertEqual(tuple(db.iterdump()), before)

            for operation in (lambda: cp._observe_locked(**args), cp._halt_locked):
                db.execute("BEGIN IMMEDIATE")
                statements = []
                db.set_trace_callback(statements.append)
                try:
                    changed = operation()
                    self.assertTrue(changed.halted)
                    self.assertEqual(changed.revision, 1)
                    self.assertTrue(db.in_transaction)
                    self.assertFalse(any(sql.strip().upper().startswith(
                        ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"))
                        for sql in statements))
                    other = sqlite3.connect(path)
                    try:
                        self.assertEqual(tuple(other.iterdump()), before)
                    finally:
                        other.close()
                finally:
                    db.set_trace_callback(None)
                    db.rollback()
                self.assertEqual(tuple(db.iterdump()), before)

            db.execute("BEGIN IMMEDIATE")
            changed = cp._observe_locked(**args)
            db.commit()
            other = sqlite3.connect(path)
            try:
                self.assertEqual(SessionEquityCheckpoint(other).snapshot(), changed)
                self.assertTrue(changed.halted)
            finally:
                other.close()
            db.close()

    def test_locked_replay_rejects_non_decimal_equal_amount_before_writes(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        cp = SessionEquityCheckpoint(db)
        initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                               proven_new_book=True)
        args = dict(session_id=initial.session_id, equity=Decimal("98000"),
                    receipt="b" * 64, expected_revision=0)
        db.execute("BEGIN IMMEDIATE")
        halted = cp._observe_locked(**args)
        db.commit()
        before = tuple(db.iterdump())
        db.execute("BEGIN IMMEDIATE")
        try:
            # Numeric equality is insufficient: int and float compare
            # equal to Decimal but are not valid money inputs.
            for invalid in (98000, 98000.0, Decimal("98000.001"),
                            Decimal("NaN"), Decimal("Infinity")):
                with self.subTest(invalid=invalid):
                    with self.assertRaisesRegex(ValueError, "INVALID_SESSION_EQUITY"):
                        cp._observe_locked(**dict(args, equity=invalid))
                    self.assertEqual(tuple(db.iterdump()), before)
            with self.assertRaisesRegex(ValueError, "INVALID_SESSION_RECEIPT"):
                cp._observe_locked(**dict(args, receipt="not-a-receipt"))
            # A valid exact replay keeps its original revision and halt.
            self.assertEqual(cp._observe_locked(**args), halted)
            self.assertEqual(tuple(db.iterdump()), before)
        finally:
            db.rollback()
        self.assertEqual(cp.snapshot(), halted)

    def test_locked_steps_reject_temp_shadow_and_attached_database(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        cp = SessionEquityCheckpoint(db)
        initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                               proven_new_book=True)
        args = dict(session_id=initial.session_id, equity=Decimal("98000"),
                    receipt="b" * 64, expected_revision=0)
        before = tuple(db.iterdump())
        for create, cleanup, error in (
            ("CREATE TEMP TABLE session_equity_checkpoint AS "
             "SELECT * FROM main.session_equity_checkpoint",
             "DROP TABLE temp.session_equity_checkpoint", "TEMP_SHADOW"),
            ("ATTACH DATABASE ':memory:' AS sibling",
             "DETACH DATABASE sibling", "ATTACHED_DATABASE"),
        ):
            with self.subTest(error=error):
                db.execute(create)
                db.execute("BEGIN IMMEDIATE")
                try:
                    for operation in (lambda: cp._observe_locked(**args),
                                      cp._halt_locked):
                        statements = []
                        db.set_trace_callback(statements.append)
                        try:
                            with self.assertRaisesRegex(ValueError, error):
                                operation()
                        finally:
                            db.set_trace_callback(None)
                        self.assertTrue(db.in_transaction)
                        self.assertFalse(any(sql.strip().upper().startswith(
                            ("INSERT", "UPDATE", "DELETE", "REPLACE",
                             "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"))
                            for sql in statements))
                finally:
                    db.rollback()
                    db.execute(cleanup)
                self.assertEqual(tuple(db.iterdump()), before)
                self.assertEqual(cp.snapshot(), initial)

    def test_replaced_checkpoint_cannot_hide_retained_halt_witness(self):
        # The common owner must ultimately prohibit singleton replacement.
        # Characterize independent history validation without relaxing it.
        for reason in ("MANUAL", "LOSS"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "equity.sqlite"
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    db.execute("PRAGMA recursive_triggers=ON")
                    cp = SessionEquityCheckpoint(db)
                    initial = cp.bootstrap("2026-12-07", Decimal("100000"), "a" * 64,
                                           proven_new_book=True)
                    if reason == "MANUAL":
                        halted = cp.halt()
                    else:
                        cp.observe(session_id=initial.session_id, equity=Decimal("98000"),
                                   receipt="b" * 64, expected_revision=0,
                                   reconciled=True, marks_verified=True)
                        halted = cp.observe(
                            session_id=initial.session_id, equity=Decimal("105000"),
                            receipt="c" * 64, expected_revision=1,
                            reconciled=True, marks_verified=True)
                    self.assertTrue(halted.halted)
                    before = tuple(db.iterdump())
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        db.execute(
                            "INSERT OR REPLACE INTO session_equity_checkpoint "
                            "SELECT id,session_id,opening_equity,last_equity,"
                            "opening_receipt,last_mark_receipt,revision,observations,"
                            "0,policy_json,policy_receipt FROM session_equity_checkpoint")
                        self.assertEqual(db.execute(
                            "SELECT halted FROM session_equity_checkpoint"
                        ).fetchone(), (0,))
                        corrupt = tuple(db.iterdump())
                        for operation in (
                            cp.snapshot, cp._halt_locked,
                            lambda: cp._observe_locked(
                                session_id=initial.session_id, equity=Decimal("106000"),
                                receipt="d" * 64, expected_revision=halted.revision),
                        ):
                            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                                operation()
                            self.assertTrue(db.in_transaction)
                            self.assertEqual(tuple(db.iterdump()), corrupt)
                    finally:
                        db.rollback()
                    self.assertEqual(tuple(db.iterdump()), before)
                finally:
                    db.close()
                reopened = sqlite3.connect(path)
                try:
                    self.assertEqual(SessionEquityCheckpoint(reopened).snapshot(), halted)
                finally:
                    reopened.close()
