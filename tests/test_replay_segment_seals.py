"""Offline bounded segment seals; no settlement authorization or compaction."""
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.bounded_local_replay import BoundedLocalReplay


def cmd(*parts):
    return json.dumps(list(parts), sort_keys=True, separators=(",", ":"))


def store(path, **overrides):
    config = dict(account="fixture", generation="g1", max_events=8,
                  segment_events=2, fee="0.02")
    config.update(overrides)
    return BoundedLocalReplay(path, **config)


BUY = cmd("dispatch", "buy", "SPY", "BUY", 3, "33.33")
FILL = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:00:00+00:00")
SELL = cmd("dispatch", "sell", "SPY", "SELL", 1, "33.33")
EXIT = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:01:00+00:00")


class ReplaySegmentSealTests(unittest.TestCase):
    def test_boundary_exit_restart_and_global_operation_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path)
            s.enroll_new()
            ack = s.execute_fixture("buy", BUY)
            fill = s.execute_fixture("fill", FILL)
            s = store(path)
            self.assertEqual(s.inspect_fixture()._positions["SPY"], [3, D("100.01")])
            sell = s.execute_fixture("sell", SELL)
            self.assertEqual(sell["broker_order_id"], "paper-00000002")
            self.assertTrue(sell["accepted"])
            exit_receipt = s.execute_fixture("exit", EXIT)
            s = store(path)
            v = s.inspect_fixture()
            self.assertEqual(v._positions["SPY"], [2, D("66.67")])
            self.assertEqual(v.account_snapshot().cash, D("99933.30"))
            self.assertEqual(v.account_snapshot().reserved_cash, D("0"))
            self.assertEqual(s.execute_fixture("buy", BUY), ack)
            self.assertEqual(s.execute_fixture("fill", FILL), fill)
            self.assertEqual(s.execute_fixture("exit", EXIT), exit_receipt)
            with self.assertRaisesRegex(ValueError, "REPLAY_OPERATION_CONFLICT"):
                s.execute_fixture("buy", SELL)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT segment,end_seq FROM segment_seals "
                                            "ORDER BY segment").fetchall(), [(1,2),(2,4)])
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 4)
            for size in (None, 3):
                with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                    store(path, segment_events=size).inspect_fixture()

    def test_seal_write_failure_rolls_back_boundary_event_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path)
            s.enroll_new()
            s.execute_fixture("buy", BUY)
            with sqlite3.connect(path) as db:
                db.execute("CREATE TRIGGER reject_seal BEFORE INSERT ON segment_seals "
                           "BEGIN SELECT RAISE(ABORT, 'injected seal failure'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected seal failure"):
                s.execute_fixture("fill", FILL)
            s = store(path)
            self.assertEqual(s.inspect_fixture().positions(), ())
            self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash, D("100.01"))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM segment_seals").fetchone()[0], 0)
                db.execute("DROP TRIGGER reject_seal")
            self.assertEqual(len(s.execute_fixture("fill", FILL)), 1)
            self.assertEqual(s.inspect_fixture()._positions["SPY"], [3, D("100.01")])

    def test_corrupt_or_missing_seal_rejects_recovery_and_retry(self):
        for sql in ("DELETE FROM segment_seals",
                    "UPDATE segment_seals SET state_digest=printf('%064d', 0)",
                    "UPDATE segment_seals SET end_seq=3"):
            with self.subTest(sql=sql), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                s = store(path)
                s.enroll_new()
                s.execute_fixture("buy", BUY)
                s.execute_fixture("fill", FILL)
                with sqlite3.connect(path) as db:
                    db.execute(sql)
                with self.assertRaisesRegex(ValueError, "REPLAY_SEGMENT_SEAL_"):
                    s.inspect_fixture()
                with self.assertRaisesRegex(ValueError, "REPLAY_SEGMENT_SEAL_"):
                    s.execute_fixture("fill", FILL)
