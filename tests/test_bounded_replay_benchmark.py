"""Descriptive synthetic replay latency; no runtime or release authorization."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns
import unittest

from alphora.broker.base import DispatchRequest
from alphora.broker.bounded_local_replay import BoundedLocalReplay, MAX_EVENTS


def store(path):
    return BoundedLocalReplay(path, account="benchmark-account",
                              generation="benchmark-generation", fee="1.00")


def command(i):
    at = datetime(2026, 11, 30, 15, tzinfo=timezone.utc) + timedelta(seconds=i)
    return json.dumps(["advance", {"SPY": "100.00"}, at.isoformat()],
                      sort_keys=True, separators=(",", ":"))


def timed(fn):
    start = perf_counter_ns()
    result = fn()
    return result, (perf_counter_ns() - start) / 1_000_000


def financial_snapshot(venue):
    s = venue.account_snapshot()
    return (s.cash, s.equity, s.reserved_cash, s.available_cash,
            venue.open_orders(), venue.positions())


def persisted_rows(path):
    with sqlite3.connect(path) as db:
        return (db.execute("SELECT * FROM enrollment").fetchall(),
                db.execute("SELECT * FROM events ORDER BY seq").fetchall())


class BoundedReplayBenchmark(unittest.TestCase):
    def test_descriptive_replay_latency_and_capacity(self):
        expected = (D("100000"), D("100000"), D("0"), D("100000"), (), ())
        child = """
import sys
from decimal import Decimal as D
from alphora.broker.bounded_local_replay import BoundedLocalReplay
s = BoundedLocalReplay(sys.argv[1], account="benchmark-account",
                       generation="benchmark-generation", fee="1.00")
v = s.inspect_fixture()
a = v.account_snapshot()
if (a.cash, a.equity, a.reserved_cash, a.available_cash,
    v.open_orders(), v.positions()) != (D("100000"), D("100000"), D("0"),
                                       D("100000"), (), ()):
    raise AssertionError("cold restart financial mismatch")
"""
        for history in (0, 64, 128, MAX_EVENTS - 1):
            with self.subTest(history=history), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                s = store(path)
                s.enroll_new()
                for i in range(history):
                    self.assertEqual(s.execute_fixture(f"advance-{i}", command(i)), [])
                self.assertEqual(financial_snapshot(s.inspect_fixture()), expected)
                self.assertEqual(len(persisted_rows(path)[1]), history)
                key, raw = f"advance-{history}", command(history)
                result, write_ms = timed(lambda: s.execute_fixture(key, raw))
                self.assertEqual(result, [])
                after = persisted_rows(path)
                self.assertEqual(len(after[1]), history + 1)
                retries, reopens = [], []
                for _ in range(10):
                    receipt, elapsed = timed(lambda: s.execute_fixture(key, raw))
                    self.assertEqual(receipt, result)
                    retries.append(elapsed)
                    snapshot, elapsed = timed(lambda: store(path).inspect_fixture())
                    self.assertEqual(financial_snapshot(snapshot), expected)
                    reopens.append(elapsed)
                proc, cold_ms = timed(lambda: subprocess.run(
                    [sys.executable, "-c", child, str(path)],
                    capture_output=True, text=True, timeout=30))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                if history + 1 == MAX_EVENTS:
                    with self.assertRaisesRegex(ValueError, "REPLAY_CAPACITY"):
                        s.execute_fixture("overflow", command(history + 1))
                    self.assertEqual(store(path).execute_fixture(key, raw), result)
                self.assertEqual(persisted_rows(path), after)
                self.assertEqual(financial_snapshot(s.inspect_fixture()), expected)
                print(f"REPLAY_BENCH history_before={history} history_after={history + 1} "
                      f"new_once_ms={write_ms:.3f} retry_median_ms={median(retries):.3f} "
                      f"reopen_median_ms={median(reopens):.3f} "
                      f"cold_process_once_ms={cold_ms:.3f}", flush=True)

    def test_last_reserved_slot_can_fill_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path)
            s.enroll_new()
            for i in range(MAX_EVENTS - 2):
                self.assertEqual(s.execute_fixture(f"advance-{i}", command(i)), [])
            buy = '["dispatch","client","SPY","BUY",50,"100.00"]'
            ack = s.execute_fixture("buy", buy)
            self.assertTrue(ack["accepted"])
            a = s.inspect_fixture().account_snapshot()
            self.assertEqual((a.cash, a.reserved_cash), (D("100000"), D("5001")))
            raw = command(MAX_EVENTS - 2)
            fill, elapsed = timed(lambda: s.execute_fixture("fill", raw))
            self.assertEqual(len(fill), 1)
            after = persisted_rows(path)
            self.assertEqual(len(after[1]), MAX_EVENTS)
            reopened = store(path)
            self.assertEqual(reopened.execute_fixture("fill", raw), fill)
            with self.assertRaisesRegex(ValueError, "REPLAY_CAPACITY"):
                reopened.execute_fixture("overflow", command(MAX_EVENTS - 1))
            v = reopened.inspect_fixture()
            a = v.account_snapshot()
            self.assertEqual((a.cash, a.equity, a.reserved_cash),
                             (D("94999"), D("99999"), D("0")))
            self.assertEqual(v.positions()[0].qty, 50)
            self.assertEqual(len(v.fills(ack["broker_order_id"])), 1)
            self.assertEqual(v.open_orders(), ())
            # Known limitation of this inert reference store: a valid
            # protective exit is refused at the cap, even after reopen.
            # The detached venue is a counterfactual, not settlement evidence.
            exit_command = '["dispatch","exit-client","SPY","SELL",50,"100.00"]'
            before_exit = financial_snapshot(v)
            detached_ack = v.dispatch(
                DispatchRequest("SPY", "SELL", 50, D("100.00")),
                client_order_id="exit-client")
            self.assertTrue(detached_ack.accepted)
            for instance in (reopened, store(path)):
                with self.assertRaisesRegex(ValueError, "REPLAY_CAPACITY"):
                    instance.execute_fixture("protective-exit", exit_command)
                self.assertEqual(instance.execute_fixture("fill", raw), fill)
                self.assertEqual(financial_snapshot(instance.inspect_fixture()),
                                 before_exit)
                self.assertEqual(persisted_rows(path), after)
            print(f"REPLAY_BENCH last_reserved_slot_fill_once_ms={elapsed:.3f}",
                  flush=True)
