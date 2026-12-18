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
