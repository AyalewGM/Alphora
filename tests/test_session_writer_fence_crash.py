"""Actual child-process exit tests for the inert P0 #42 journal.

These test only the local SQLite commit boundary. They do not prove external
authority publication, authenticated settlement or operational writer admission.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.session_writer_fence import SessionWriterFence


SESSION = "2026-11-27"
GENESIS = "a" * 64
WORK = "b" * 64
COMMAND = "c" * 64
SETTLEMENT = "d" * 64
TRANSITION = "e" * 64
OTHER = "f" * 64

# Exit without running Python finally blocks or closing SQLite explicitly.
# The child runs the real journal operation; only the connection's COMMIT
# boundary is instrumented. Distinct exit codes prove the intended cut point.
_CHILD = """
import os
import sqlite3
import sys
from alphora.session_writer_fence import SessionWriterFence

path, mode, action, phase, session, genesis, work, command, settlement, transition = sys.argv[1:]

class CutConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sql == "COMMIT" and phase == "before":
            if not self.in_transaction:
                raise AssertionError("missing transaction at cut")
            os._exit(71)
        cursor = super().execute(sql, parameters)
        if sql == "COMMIT" and phase == "after":
            if self.in_transaction:
                raise AssertionError("transaction still active after COMMIT")
            os._exit(72)
        return cursor

db = sqlite3.connect(path, isolation_level=None, factory=CutConnection)
if db.execute("PRAGMA journal_mode").fetchone() != (mode,):
    raise AssertionError("unexpected journal mode")
db.execute("PRAGMA synchronous=FULL")
fence = SessionWriterFence(db, session_id=session, genesis_receipt=genesis)
if action == "CLAIM":
    fence.claim(work, command, expected_revision=1)
elif action == "COMPLETE":
    fence.complete(work, settlement)
elif action == "FREEZE":
    fence.freeze(transition, expected_revision=3)
raise AssertionError("expected process termination before method returned")
"""


class SessionWriterFenceCrashTests(unittest.TestCase):
    def connect(self, path):
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def fence(self, db):
        return SessionWriterFence(db, session_id=SESSION, genesis_receipt=GENESIS)

    def test_hard_exit_at_commit_boundary_preserves_exact_history(self):
        root = Path(__file__).resolve().parents[1]
        for mode in ("delete", "wal"):
            for action, work_id, receipt in (
                ("CLAIM", WORK, COMMAND),
                ("COMPLETE", WORK, SETTLEMENT),
                ("FREEZE", None, TRANSITION),
            ):
                for phase, exit_code in (("before", 71), ("after", 72)):
                    with self.subTest(mode=mode, action=action, phase=phase):
                        with tempfile.TemporaryDirectory() as folder:
                            path = Path(folder) / "journal.db"
                            with closing(self.connect(path)) as db:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                                fence = self.fence(db)
                                fence.bootstrap()
                                if action != "CLAIM":
                                    fence.claim(WORK, COMMAND, expected_revision=1)
                                if action == "FREEZE":
                                    fence.complete(WORK, SETTLEMENT)
                                predecessor = fence.candidate_anchor()
                                before_state = fence.snapshot()
                                successor = fence.propose_anchored_append(
                                    predecessor, action=action, work_id=work_id,
                                    receipt=receipt)
                            child = subprocess.run(
                                [sys.executable, "-c", _CHILD, str(path), mode,
                                 action, phase, SESSION, GENESIS, WORK, COMMAND,
                                 SETTLEMENT, TRANSITION],
                                cwd=root, capture_output=True, text=True, timeout=20,
                            )
                            self.assertEqual(child.returncode, exit_code, child.stderr)
                            with closing(self.connect(path)) as db:
                                fence = self.fence(db)
                                expected = predecessor if phase == "before" else successor
                                rejected = successor if phase == "before" else predecessor
                                state = fence.verify_anchored_snapshot(expected)
                                with self.assertRaisesRegex(
                                    ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                                    fence.verify_anchored_snapshot(rejected)
                                if phase == "before":
                                    self.assertEqual(state, before_state)
                                    self.assertEqual(fence.propose_anchored_append(
                                        predecessor, action=action, work_id=work_id,
                                        receipt=receipt), successor)
                                else:
                                    self.assertEqual(state.revision, before_state.revision + 1)
                                    if action == "CLAIM":
                                        self.assertEqual(state.pending, (WORK,))
                                        with self.assertRaisesRegex(
                                            ValueError, "SESSION_FENCE_WORK_REQUIRES_RECOVERY"):
                                            fence.claim(WORK, COMMAND,
                                                        expected_revision=state.revision)
                                    elif action == "COMPLETE":
                                        self.assertEqual(state.pending, ())
                                        self.assertEqual(fence.complete(WORK, SETTLEMENT), state)
                                        with self.assertRaisesRegex(
                                            ValueError, "SESSION_FENCE_CONFLICTING_COMPLETION"):
                                            fence.complete(WORK, OTHER)
                                    else:
                                        self.assertEqual(state.freeze_receipt, TRANSITION)
                                        self.assertEqual(fence.freeze(
                                            TRANSITION, expected_revision=before_state.revision), state)
                                        with self.assertRaisesRegex(
                                            ValueError, "SESSION_FENCE_FROZEN"):
                                            fence.claim(OTHER, COMMAND,
                                                        expected_revision=state.revision)
                                self.assertEqual(fence.candidate_anchor(), expected)
                                self.assertFalse(db.in_transaction)
