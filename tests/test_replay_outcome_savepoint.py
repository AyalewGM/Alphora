"""Test-only SQLite savepoint evidence for the actual archived replay store.

Private transaction access below is deliberately confined to this isolated
synthetic fixture. Local outcome rows are NOT authenticated receipts, do not
resolve the authority fence, and are never used to authorize execution.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.bounded_local_replay import _ReplayCheckpointTransaction
from test_replay_segment_seals import store, cmd, BUY, FILL
from test_session_authority_checkpoint_admission import Gate


class InjectedAbort(Exception):
    pass


def financial_rows(db):
    return tuple(tuple(db.execute("SELECT * FROM " + table + " ORDER BY 1"))
                 for table in ("enrollment", "events", "archive_events",
                               "segment_seals"))


class ReplayOutcomeSavepointTests(unittest.TestCase):
    def exercise(self, outcome):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(guarded_authority=authority, archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          reserve_one_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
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
                           "outcome TEXT CHECK(outcome IN ('ABORTED','COMMITTED')), "
                           "digest TEXT NOT NULL)")
                db.commit()
                before = financial_rows(db)
            # Exercise the real replay mutation and archive move under an outer
            # provider transaction; no operational gate is supplied or cleared.
            def attempt():
                with replay._transaction() as db:
                    db.execute("SAVEPOINT financial")
                    tx = _ReplayCheckpointTransaction(replay, db)
                    try:
                        result = tx.execute_fixture("replace", cmd(
                            "replace_sell_v1", old_id, "replacement", "33.33"))
                        self.assertTrue(result["dispatch"]["accepted"])
                        successor = tx.checkpoint_digest()
                        self.assertNotEqual(successor, prior)
                        self.assertEqual(db.execute(
                            "SELECT count(*) FROM archive_events").fetchone()[0], 4)
                        self.assertEqual(db.execute(
                            "SELECT count(*) FROM segment_seals").fetchone()[0], 2)
                        if outcome == "ABORTED":
                            raise InjectedAbort()
                    except InjectedAbort:
                        tx._active = False
                        db.execute("ROLLBACK TO financial")
                        db.execute("RELEASE financial")
                        self.assertEqual(financial_rows(db), before)
                        self.assertEqual(replay._checkpoint_digest_in_transaction(db),
                                         prior)
                        digest = prior
                    else:
                        tx._require_active()
                        tx._active = False
                        db.execute("RELEASE financial")
                        digest = successor
                    finally:
                        tx._active = False
                    with self.assertRaisesRegex(ValueError, "REPLAY_TRANSACTION_CLOSED"):
                        tx.checkpoint_digest()
                    db.execute("INSERT INTO fixture_outcome VALUES (?, ?, ?)",
                               ("synthetic-attempt", outcome, digest))
                    return digest

            if outcome == "FAIL_MARKER":
                # An invalid outcome insert after RELEASE must roll back the
                # entire outer transaction, not commit the financial successor.
                with self.assertRaises(sqlite3.IntegrityError):
                    attempt()
                expected_digest = prior
                expected_rows = []
            else:
                expected_digest = attempt()
                expected_rows = [("synthetic-attempt", outcome, expected_digest)]
            cold = store(path, **config)
            self.assertEqual(cold.checkpoint_digest_fixture(), expected_digest)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM fixture_outcome").fetchall(),
                                 expected_rows)
                if outcome != "COMMITTED":
                    self.assertEqual(financial_rows(db), before)
            venue = cold.inspect_fixture()
            self.assertEqual(venue.positions()[0].qty, 3)
            if outcome == "COMMITTED":
                self.assertEqual(venue.order_status(old_id).status, "CANCELLED")
                self.assertIsNotNone(venue.order_by_client("replacement"))
            else:
                self.assertEqual(venue.order_status(old_id).status, "ACCEPTED")
                self.assertIsNone(venue.order_by_client("replacement"))
            # In this test the independent gate was never advanced or recovered.
            self.assertEqual(gate.state(), (1, prior, None))

    def test_savepoint_rollback_retains_local_abort_marker(self):
        self.exercise("ABORTED")

    def test_successor_and_local_marker_commit_together(self):
        self.exercise("COMMITTED")

    def test_failed_marker_write_rolls_back_successor(self):
        self.exercise("FAIL_MARKER")
