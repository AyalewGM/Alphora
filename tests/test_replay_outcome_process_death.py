"""Process-death evidence for local archived replay outcome atomicity.

Synthetic local markers only: no authentication, recovery, or admission.
The authority remains at the predecessor throughout these tests.
"""
from contextlib import closing
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.bounded_local_replay import _ReplayCheckpointTransaction
from test_replay_outcome_savepoint import financial_rows
from test_replay_segment_seals import store, cmd, BUY, FILL
from test_session_authority_checkpoint_admission import Gate


def _config():
    return dict(guarded_authority="a" * 64, archive_sealed_fixture=True,
                reserve_archive_exit_fixture=True,
                reserve_one_replacement_fixture=True)


def _crash_worker(path, old_id, prior, outcome, after_commit):
    replay = store(Path(path), **_config())
    with replay._transaction() as db:
        db.execute("SAVEPOINT financial")
        tx = _ReplayCheckpointTransaction(replay, db)
        try:
            result = tx.execute_fixture("replace", cmd(
                "replace_sell_v1", old_id, "replacement", "33.33"))
            if not result["dispatch"]["accepted"]:
                raise RuntimeError("replacement refused")
            successor = tx.checkpoint_digest()
            if successor == prior or db.execute(
                    "SELECT count(*) FROM archive_events").fetchone()[0] != 4:
                raise RuntimeError("expected financial and archive changes")
            tx._require_active()
        finally:
            tx._active = False
        if outcome == "ABORTED":
            db.execute("ROLLBACK TO financial")
            digest = replay._checkpoint_digest_in_transaction(db)
            if digest != prior:
                raise RuntimeError("rollback digest mismatch")
        else:
            digest = successor
        db.execute("RELEASE financial")
        db.execute("INSERT INTO fixture_outcome VALUES (?, ?, ?)",
                   ("synthetic-attempt", outcome, digest))
        if not after_commit:
            os._exit(71)
    os._exit(72)


class ReplayOutcomeProcessDeathTests(unittest.TestCase):
    def exercise(self, outcome, after_commit):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.db"
            replay = store(path, **_config())
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", "a" * 64,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
                prior = tx.checkpoint_digest()
            old_id = sell["broker_order_id"]
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE fixture_outcome (attempt TEXT PRIMARY KEY, "
                           "outcome TEXT NOT NULL, digest TEXT NOT NULL)")
                db.commit()
                before = financial_rows(db)
            ctx = multiprocessing.get_context("spawn")
            process = ctx.Process(target=_crash_worker,
                                  args=(str(path), old_id, prior, outcome, after_commit))
            process.start()
            try:
                process.join(30)
                self.assertFalse(process.is_alive(), "child timed out")
                self.assertEqual(process.exitcode, 72 if after_commit else 71)
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(10)
                process.close()
            cold = store(path, **_config())
            digest = cold.checkpoint_digest_fixture()
            committed = after_commit and outcome == "COMMITTED"
            with closing(sqlite3.connect(path)) as db:
                expected = [("synthetic-attempt", outcome, digest)] if after_commit else []
                self.assertEqual(db.execute("SELECT * FROM fixture_outcome").fetchall(),
                                 expected)
                if committed:
                    self.assertNotEqual(digest, prior)
                    self.assertEqual(db.execute(
                        "SELECT count(*) FROM archive_events").fetchone()[0], 4)
                    self.assertEqual(db.execute(
                        "SELECT count(*) FROM segment_seals").fetchone()[0], 2)
                else:
                    self.assertEqual(digest, prior)
                    self.assertEqual(financial_rows(db), before)
            venue = cold.inspect_fixture()
            self.assertEqual(venue.positions()[0].qty, 3)
            self.assertEqual(venue.order_status(old_id).status,
                             "CANCELLED" if committed else "ACCEPTED")
            self.assertEqual(venue.order_by_client("replacement") is not None,
                             committed)
            # No recovery or confirmation is attempted; even the positive
            # local marker is not evidence of authenticated terminal sealing.
            self.assertEqual(gate.state(), (1, prior, None))

    def test_abort_marker_crash_before_commit(self):
        self.exercise("ABORTED", False)

    def test_abort_marker_crash_after_commit(self):
        self.exercise("ABORTED", True)

    def test_successor_crash_before_commit(self):
        self.exercise("COMMITTED", False)

    def test_successor_crash_after_commit(self):
        self.exercise("COMMITTED", True)
