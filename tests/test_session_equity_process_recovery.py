"""Actual checkpoint-process crash coverage; not operational rollover acceptance."""
from contextlib import closing
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint


# Terminate at the actual COMMIT boundary, without allowing Python cleanup.
# This child only opens an isolated synthetic checkpoint, never a book or
# registry. Successful isolated replay is not permission to replay a protected
# financial operation or to clear a registry PENDING/LOSS state.
_CHILD = """
import json
import os
import sqlite3
import sys
from decimal import Decimal
from alphora.session_equity import SessionEquityCheckpoint

path, operation, phase, raw = sys.argv[1:]
class CrashConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if sql.strip().upper() == "COMMIT":
            if phase == "before":
                os._exit(91)
            super().execute(sql, *args, **kwargs)
            os._exit(91)
        return super().execute(sql, *args, **kwargs)

db = sqlite3.connect(path, isolation_level=None, factory=CrashConnection)
db.execute("PRAGMA synchronous=FULL")
params = json.loads(raw)
for key in ("equity", "opening_equity"):
    if key in params:
        params[key] = Decimal(params[key])
getattr(SessionEquityCheckpoint(db), operation)(**params)
raise AssertionError("checkpoint did not reach COMMIT")
"""


def _digest(label):
    return hashlib.sha256(label.encode("ascii")).hexdigest()


def _connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA synchronous=FULL")
    return db


class SessionEquityProcessRecoveryTests(unittest.TestCase):
    def crash(self, path, operation, phase, params):
        result = subprocess.run(
            [sys.executable, "-c", _CHILD, str(path), operation, phase,
             json.dumps(params, default=str)],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 91, result.stderr + result.stdout)

    def test_checkpoint_rollover_and_loss_survive_process_death(self):
        for journal in ("delete", "wal"):
            for opening in ("105000", "95000"):
                for phase in ("before", "after"):
                    with self.subTest(journal=journal, opening=opening, phase=phase):
                        self.exercise(journal, opening, phase)

    def exercise(self, journal, opening, phase):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "checkpoint.sqlite"
            with closing(_connect(path)) as db:
                self.assertEqual(db.execute(
                    "PRAGMA journal_mode=" + journal).fetchone()[0], journal)
                store = SessionEquityCheckpoint(db)
                state = store.bootstrap(
                    "2026-11-02", D("100000"), _digest("genesis"),
                    proven_new_book=True)
                closes = (["105000"] if opening == "105000" else
                          ["98500", "97000", "95600", "95000"])
                for index, close in enumerate(closes):
                    state = store.observe(
                        session_id=state.session_id, equity=D(close),
                        receipt=_digest("close-" + str(index)),
                        expected_revision=state.revision, reconciled=True,
                        marks_verified=True)
                    self.assertFalse(state.halted)
                    params = dict(
                        previous_session=state.session_id,
                        next_session=f"2026-11-{index + 3:02d}",
                        opening_equity=D(close),
                        opening_receipt=_digest("open-" + str(index)),
                        opening_source_receipt=_digest("source-" + str(index)),
                        expected_revision=state.revision, reconciled=True,
                        zero_pending=True, verified_calendar=True)
                    if index != len(closes) - 1:
                        state = store.rollover(**params)
                prior, history = state, store._immutable_history()

            self.crash(path, "rollover", phase, params)
            with closing(_connect(path)) as db:
                store = SessionEquityCheckpoint(db)
                observed = store.snapshot()
                if phase == "before":
                    self.assertEqual(observed, prior)
                    self.assertEqual(store._immutable_history(), history)
                else:
                    self.assertEqual(observed.session_id, params["next_session"])
                    self.assertEqual(observed.opening_equity, D(opening))
                    self.assertEqual(observed.revision, prior.revision + 1)
                    self.assertEqual(observed.observations, 0)
                # Isolated checkpoint only: compare the exact durable result
                # before/after replay; do not infer protected CAS recovery.
                committed = store.rollover(**params)
                self.assertEqual(store.rollover(**params), committed)
                actual = store._immutable_history()
                self.assertEqual(actual[:2], history[:2])
                self.assertEqual(actual[2][:-1], history[2])
                self.assertEqual(len(actual[2]), len(history[2]) + 1)
                self.assertEqual(actual[3], history[3])
                with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                    store.rollover(**{**params, "expected_revision":
                                      params["expected_revision"] + 1})
                floor = D(opening) * D("0.98")
                above = store.observe(
                    session_id=committed.session_id, equity=floor + D("0.01"),
                    receipt=_digest("above"), expected_revision=committed.revision,
                    reconciled=True, marks_verified=True)
                self.assertFalse(above.halted)
                loss = dict(session_id=above.session_id, equity=floor,
                            receipt=_digest("loss"), expected_revision=above.revision,
                            reconciled=True, marks_verified=True)
                pre_loss = store._immutable_history()

            self.crash(path, "observe", phase, loss)
            with closing(_connect(path)) as db:
                store = SessionEquityCheckpoint(db)
                recovered = store.snapshot()
                if phase == "before":
                    self.assertEqual(recovered, above)
                    self.assertEqual(store._immutable_history(), pre_loss)
                else:
                    self.assertTrue(recovered.halted)
                    self.assertEqual(recovered.revision, above.revision + 1)
                    self.assertEqual(recovered.last_equity, floor)
                latched = store.observe(**loss)
                self.assertTrue(latched.halted)
                self.assertEqual(store.observe(**loss), latched)
                self.assertEqual(store._immutable_history()[3], (
                    (above.session_id, "LOSS", above.revision + 1,
                     loss["receipt"]),))
                down = store.observe(
                    **{**loss, "equity": D("102000") if opening == "105000"
                       else floor - D("0.01"), "receipt": _digest("down"),
                       "expected_revision": latched.revision})
                self.assertTrue(down.halted)
                rebound = store.observe(
                    **{**loss, "equity": D(opening), "receipt": _digest("rebound"),
                       "expected_revision": down.revision})
                self.assertTrue(rebound.halted)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                 [("ok",)])
            with closing(_connect(path)) as db:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), rebound)
                self.assertEqual(store._immutable_history()[3], (
                    (above.session_id, "LOSS", above.revision + 1,
                     loss["receipt"]),))


if __name__ == "__main__":
    unittest.main()
