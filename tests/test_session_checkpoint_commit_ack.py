"""Synthetic actual-checkpoint commit acknowledgement regressions for #42.

No runtime authorization: a caller must verify durable evidence after an
uncertain outcome. These tests do not simulate physical power loss.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class _CommitFaultConnection(sqlite3.Connection):
    fault = None
    rollback_attempts = 0

    def execute(self, sql, parameters=()):
        if sql == "ROLLBACK":
            self.rollback_attempts += 1
        if sql == "COMMIT" and self.fault is not None:
            fault, self.fault = self.fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected commit acknowledgement failure")
        return super().execute(sql, parameters)


class SessionCheckpointCommitAckTests(unittest.TestCase):
    def _case(self, operation, mode, fault):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.db"
            with closing(sqlite3.connect(path, isolation_level=None,
                                         factory=_CommitFaultConnection)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                                 (mode.lower(),))
                db.execute("PRAGMA synchronous=FULL")
                store = SessionEquityCheckpoint(db)
                genesis = store.bootstrap("2026-12-16", D("100000"), "a" * 64,
                                          proven_new_book=True)
                if operation == "rollover":
                    before = store.observe(session_id=genesis.session_id,
                                           equity=D("105000"), receipt="b" * 64,
                                           expected_revision=genesis.revision,
                                           reconciled=True, marks_verified=True)
                    kwargs = dict(previous_session=before.session_id,
                                  next_session="2026-12-17",
                                  opening_equity=D("105000"), opening_receipt="c" * 64,
                                  expected_revision=before.revision,
                                  reconciled=True, zero_pending=True,
                                  verified_calendar=True)
                    invoke = lambda checkpoint: checkpoint.rollover(**kwargs)
                else:
                    kwargs = dict(session_id=genesis.session_id, equity=D("98000"),
                                  receipt="b" * 64, expected_revision=genesis.revision,
                                  reconciled=True, marks_verified=True)
                    if operation == "fatal":
                        before = store.observe(**kwargs)
                        invoke = lambda checkpoint: checkpoint.halt(reason="FATAL")
                    else:
                        before = genesis
                        invoke = lambda checkpoint: checkpoint.observe(**kwargs)
                dump_before = tuple(db.iterdump())
                db.fault = fault
                with self.assertRaisesRegex(sqlite3.OperationalError,
                                            "injected commit acknowledgement failure"):
                    invoke(store)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.rollback_attempts, int(fault == "before"))
            with closing(sqlite3.connect(path, isolation_level=None)) as reopened:
                store = SessionEquityCheckpoint(reopened)
                recovered = store.snapshot()
                if fault == "before":
                    self.assertEqual(recovered, before)
                    self.assertEqual(tuple(reopened.iterdump()), dump_before)
                else:
                    self.assertEqual(recovered.revision, before.revision + 1)
                    if operation == "rollover":
                        self.assertEqual(recovered.session_id, "2026-12-17")
                        self.assertEqual(recovered.opening_equity, D("105000"))
                        self.assertFalse(recovered.halted)
                    else:
                        self.assertTrue(recovered.halted)
                        if operation == "fatal":
                            self.assertEqual(recovered.permanent_veto_reason, "FATAL")
                    # After durable verification, an exact replay is idempotent.
                    dump_after = tuple(reopened.iterdump())
                    self.assertEqual(invoke(store), recovered)
                    self.assertEqual(tuple(reopened.iterdump()), dump_after)
                self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchall(),
                                 [("ok",)])

    def test_loss_commit_acknowledgement(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("loss", mode, fault)

    def test_fatal_after_loss_commit_acknowledgement(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("fatal", mode, fault)

    def test_rollover_commit_acknowledgement(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("rollover", mode, fault)


class _ReleaseFaultConnection(sqlite3.Connection):
    release_fault = None
    fail_outer_rollback = False

    def execute(self, sql, parameters=()):
        if sql.startswith("RELEASE SAVEPOINT ") and self.release_fault is not None:
            fault, self.release_fault = self.release_fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected release acknowledgement failure")
        if sql == "ROLLBACK" and self.fail_outer_rollback:
            self.fail_outer_rollback = False
            raise sqlite3.OperationalError("injected outer rollback failure")
        return super().execute(sql, parameters)


class SessionCheckpointReleaseAckTests(unittest.TestCase):
    def _case(self, mode, operation, fault, fail_rollback=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.db"
            with closing(sqlite3.connect(path, isolation_level=None,
                                         factory=_ReleaseFaultConnection)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                                 (mode.lower(),))
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE outer_marker (id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO outer_marker VALUES (1)")
                store = SessionEquityCheckpoint(db)
                genesis = store.bootstrap("2026-12-16", D("100000"), "a" * 64,
                                          proven_new_book=True)
                kwargs = dict(session_id=genesis.session_id, equity=D("98000"),
                              receipt="b" * 64, expected_revision=genesis.revision,
                              reconciled=True, marks_verified=True)
                if operation == "fatal":
                    before = store.observe(**kwargs)
                    invoke = lambda: store.halt(reason="FATAL")
                else:
                    before = genesis
                    invoke = lambda: store.observe(**kwargs)
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO outer_marker VALUES (2)")
                db.release_fault = fault
                db.fail_outer_rollback = fail_rollback
                with self.assertRaisesRegex(sqlite3.OperationalError,
                                            "injected release acknowledgement failure"):
                    invoke()
                if fail_rollback:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute("COMMIT")
                elif fault == "before":
                    # Verified savepoint cleanup permits unrelated outer work.
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(store.snapshot(), before)
                    db.execute("COMMIT")
                else:
                    # Lost RELEASE acknowledgement: no provisional effects
                    # may survive a caller that catches the original error.
                    self.assertFalse(db.in_transaction)
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("COMMIT")
            with closing(sqlite3.connect(path, isolation_level=None)) as reopened:
                self.assertEqual(SessionEquityCheckpoint(reopened).snapshot(), before)
                self.assertEqual(reopened.execute("SELECT id FROM outer_marker ORDER BY id").fetchall(),
                                 [(1,), (2,)] if fault == "before" else [(1,)])
                self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchall(),
                                 [("ok",)])

    def test_nested_release_acknowledgement_preserves_only_verified_effects(self):
        for mode in ("DELETE", "WAL"):
            for operation in ("loss", "fatal"):
                for fault in ("before", "after"):
                    with self.subTest(mode=mode, operation=operation, fault=fault):
                        self._case(mode, operation, fault)

    def test_nested_release_and_rollback_failure_discards_connection(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                self._case(mode, "fatal", "after", fail_rollback=True)


class _RollbackFaultConnection(_CommitFaultConnection):
    rollback_fault = None

    def execute(self, sql, parameters=()):
        if sql == "ROLLBACK" and self.rollback_fault is not None:
            fault, self.rollback_fault = self.rollback_fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected rollback acknowledgement failure")
        return super().execute(sql, parameters)


class SessionCheckpointOwnedRollbackAckTests(unittest.TestCase):
    def test_uncertain_owned_rollback_discards_connection(self):
        for mode in ("DELETE", "WAL"):
            for operation in ("loss", "fatal"):
                for fault in ("before", "after"):
                    with self.subTest(mode=mode, operation=operation, fault=fault):
                        with tempfile.TemporaryDirectory() as directory:
                            path = Path(directory) / "checkpoint.db"
                            with closing(sqlite3.connect(
                                    path, isolation_level=None,
                                    factory=_RollbackFaultConnection)) as db:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode=" + mode).fetchone(),
                                    (mode.lower(),))
                                db.execute("PRAGMA synchronous=FULL")
                                store = SessionEquityCheckpoint(db)
                                genesis = store.bootstrap(
                                    "2026-12-16", D("100000"), "a" * 64,
                                    proven_new_book=True)
                                kwargs = dict(session_id=genesis.session_id,
                                              equity=D("98000"), receipt="b" * 64,
                                              expected_revision=genesis.revision,
                                              reconciled=True, marks_verified=True)
                                before = (store.observe(**kwargs)
                                          if operation == "fatal" else genesis)
                                dump_before = tuple(db.iterdump())
                                db.fault = "before"
                                db.rollback_fault = fault
                                with self.assertRaisesRegex(
                                        sqlite3.OperationalError,
                                        "injected commit acknowledgement failure") as caught:
                                    if operation == "fatal":
                                        store.halt(reason="FATAL")
                                    else:
                                        store.observe(**kwargs)
                                self.assertTrue(any(
                                    "injected rollback acknowledgement failure" in note
                                    for note in caught.exception.__notes__))
                                with self.assertRaises(sqlite3.ProgrammingError):
                                    db.execute("COMMIT")
                            with closing(sqlite3.connect(
                                    path, isolation_level=None)) as reopened:
                                self.assertEqual(
                                    SessionEquityCheckpoint(reopened).snapshot(), before)
                                self.assertEqual(tuple(reopened.iterdump()), dump_before)
                                self.assertEqual(reopened.execute(
                                    "PRAGMA integrity_check").fetchall(), [("ok",)])


class _EntryFaultConnection(sqlite3.Connection):
    entry_fault = None
    entry_kind = None

    def execute(self, sql, parameters=()):
        matches = (sql == "BEGIN IMMEDIATE" if self.entry_kind == "owned"
                   else sql.startswith("SAVEPOINT "))
        if matches and self.entry_fault is not None:
            fault, self.entry_fault = self.entry_fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected checkpoint entry acknowledgement failure")
        return super().execute(sql, parameters)


class SessionCheckpointEntryAckTests(unittest.TestCase):
    def test_uncertain_entry_acknowledgement_contains_provisional_work(self):
        for mode in ("DELETE", "WAL"):
            for kind in ("owned", "nested"):
                for fault in ("before", "after"):
                    with self.subTest(mode=mode, kind=kind, fault=fault):
                        with tempfile.TemporaryDirectory() as directory:
                            path = Path(directory) / "checkpoint.db"
                            with closing(sqlite3.connect(
                                    path, isolation_level=None,
                                    factory=_EntryFaultConnection)) as db:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode=" + mode).fetchone(),
                                    (mode.lower(),))
                                db.execute("PRAGMA synchronous=FULL")
                                db.execute("CREATE TABLE outer_marker (id INTEGER PRIMARY KEY)")
                                db.execute("INSERT INTO outer_marker VALUES (1)")
                                store = SessionEquityCheckpoint(db)
                                before = store.bootstrap(
                                    "2026-12-16", D("100000"), "a" * 64,
                                    proven_new_book=True)
                                if kind == "nested":
                                    db.execute("BEGIN IMMEDIATE")
                                    db.execute("INSERT INTO outer_marker VALUES (2)")
                                db.entry_kind, db.entry_fault = kind, fault
                                with self.assertRaisesRegex(
                                        sqlite3.OperationalError,
                                        "injected checkpoint entry acknowledgement failure"):
                                    store.observe(
                                        session_id=before.session_id, equity=D("98000"),
                                        receipt="b" * 64, expected_revision=before.revision,
                                        reconciled=True, marks_verified=True)
                                preserve_outer = kind == "nested" and fault == "after"
                                self.assertEqual(db.in_transaction, preserve_outer)
                                self.assertEqual(store.snapshot(), before)
                                if preserve_outer:
                                    # Verified cleanup of the created savepoint.
                                    db.execute("COMMIT")
                                else:
                                    # Unknown/missing savepoint or owned entry:
                                    # there is no remaining provisional transaction.
                                    with self.assertRaises(sqlite3.OperationalError):
                                        db.execute("COMMIT")
                            with closing(sqlite3.connect(
                                    path, isolation_level=None)) as reopened:
                                store = SessionEquityCheckpoint(reopened)
                                self.assertEqual(store.snapshot(), before)
                                self.assertEqual(reopened.execute(
                                    "SELECT id FROM outer_marker ORDER BY id").fetchall(),
                                    [(1,), (2,)] if preserve_outer else [(1,)])
                                self.assertEqual(reopened.execute(
                                    "PRAGMA integrity_check").fetchall(), [("ok",)])
                                # A fresh verified observation still trips the loss gate.
                                halted = store.observe(
                                    session_id=before.session_id, equity=D("98000"),
                                    receipt="b" * 64, expected_revision=before.revision,
                                    reconciled=True, marks_verified=True)
                                self.assertTrue(halted.halted)
                                self.assertEqual(halted.revision, before.revision + 1)


class _RecoveryStateFaultConnection(_CommitFaultConnection):
    fail_state_inspection = False

    @property
    def in_transaction(self):
        if self.fail_state_inspection:
            self.fail_state_inspection = False
            raise sqlite3.OperationalError("injected recovery state inspection failure")
        return super().in_transaction

    def execute(self, sql, parameters=()):
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError:
            if sql == "COMMIT":
                self.fail_state_inspection = True
            raise


class SessionCheckpointRecoveryStateTests(unittest.TestCase):
    def test_owned_commit_and_state_inspection_failure_discards_connection(self):
        for mode in ("DELETE", "WAL"):
            for operation in ("loss", "fatal"):
                for fault in ("before", "after"):
                    with self.subTest(mode=mode, operation=operation, fault=fault):
                        with tempfile.TemporaryDirectory() as directory:
                            path = Path(directory) / "checkpoint.db"
                            with closing(sqlite3.connect(
                                    path, isolation_level=None,
                                    factory=_RecoveryStateFaultConnection)) as db:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode=" + mode).fetchone(),
                                    (mode.lower(),))
                                db.execute("PRAGMA synchronous=FULL")
                                store = SessionEquityCheckpoint(db)
                                genesis = store.bootstrap(
                                    "2026-12-16", D("100000"), "a" * 64,
                                    proven_new_book=True)
                                kwargs = dict(session_id=genesis.session_id,
                                              equity=D("98000"), receipt="b" * 64,
                                              expected_revision=genesis.revision,
                                              reconciled=True, marks_verified=True)
                                before = (store.observe(**kwargs)
                                          if operation == "fatal" else genesis)
                                dump_before = tuple(db.iterdump())
                                db.fault = fault
                                with self.assertRaisesRegex(
                                        sqlite3.OperationalError,
                                        "injected commit acknowledgement failure") as caught:
                                    if operation == "fatal":
                                        store.halt(reason="FATAL")
                                    else:
                                        store.observe(**kwargs)
                                self.assertTrue(any(
                                    "injected recovery state inspection failure" in note
                                    for note in caught.exception.__notes__))
                                with self.assertRaises(sqlite3.ProgrammingError):
                                    db.execute("COMMIT")
                            with closing(sqlite3.connect(
                                    path, isolation_level=None)) as reopened:
                                store = SessionEquityCheckpoint(reopened)
                                recovered = store.snapshot()
                                if fault == "before":
                                    self.assertEqual(recovered, before)
                                    self.assertEqual(tuple(reopened.iterdump()), dump_before)
                                else:
                                    self.assertEqual(recovered.revision, before.revision + 1)
                                    self.assertTrue(recovered.halted)
                                    if operation == "fatal":
                                        self.assertEqual(recovered.permanent_veto_reason,
                                                         "FATAL")
                                    dump_after = tuple(reopened.iterdump())
                                    replayed = (store.halt(reason="FATAL")
                                                if operation == "fatal"
                                                else store.observe(**kwargs))
                                    self.assertEqual(replayed, recovered)
                                    self.assertEqual(tuple(reopened.iterdump()), dump_after)
                                self.assertEqual(reopened.execute(
                                    "PRAGMA integrity_check").fetchall(), [("ok",)])
