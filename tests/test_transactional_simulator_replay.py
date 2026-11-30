"""Test-only transactional replay experiment for the existing paper simulator.

Not a venue adapter, risk authority, recovery permission, or runtime feature.
All inputs are synthetic fixtures. The SQLite store shares a local failure
domain and cannot authenticate a restored or maliciously rewritten history.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest

from alphora.broker.base import DispatchRequest
from alphora.broker.paper import PaperBrokerAdapter


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      default=str, allow_nan=False)


def buy(client, qty, price="100"):
    return ["dispatch", client, "SPY", "BUY", qty, price]


def apply(venue, command):
    if command[0] == "dispatch":
        _, client, symbol, side, qty, price = command
        return asdict(venue.dispatch(
            DispatchRequest(symbol, side, qty, D(price)),
            client_order_id=client))
    if command[0] == "cancel":
        return asdict(venue.cancel(command[1]))
    if command[0] == "advance":
        return [asdict(event) for event in venue.advance(
            {symbol: D(price) for symbol, price in command[1].items()},
            at=datetime.fromisoformat(command[2]))]
    raise ValueError("UNKNOWN_FIXTURE_COMMAND")


class FixtureReplay:
    """Replay the real simulator inside a single SQLite writer transaction.

    No mutable simulator survives a rollback. Store commands and their exact
    results together, and rebuild the venue before each operation. This is
    intentionally unbounded test code, not an operational store design.
    """
    def __init__(self, db):
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS fixture_event ("
                   "seq INTEGER PRIMARY KEY, operation TEXT UNIQUE NOT NULL, "
                   "command TEXT NOT NULL, receipt TEXT NOT NULL)")

    def rebuild(self):
        venue = PaperBrokerAdapter(fee_per_order=D("1"))
        for expected, (seq, command, receipt) in enumerate(self.db.execute(
                "SELECT seq, command, receipt FROM fixture_event ORDER BY seq"), 1):
            if seq != expected or encoded(apply(venue, json.loads(command))) != receipt:
                raise ValueError("FIXTURE_HISTORY_MISMATCH")
        return venue

    def execute(self, operation, command):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            venue = self.rebuild()
            raw = encoded(command)
            previous = self.db.execute(
                "SELECT command, receipt FROM fixture_event WHERE operation = ?",
                (operation,)).fetchone()
            if previous is not None:
                if previous[0] != raw:
                    raise ValueError("FIXTURE_OPERATION_CONFLICT")
                result = previous[1]
            else:
                result = encoded(apply(venue, command))
                self.db.execute(
                    "INSERT INTO fixture_event(operation, command, receipt) VALUES (?, ?, ?)",
                    (operation, raw, result))
            self.db.execute("COMMIT")
            return json.loads(result)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise


def connect(path, factory=sqlite3.Connection):
    db = sqlite3.connect(path, isolation_level=None, timeout=10, factory=factory)
    db.execute("PRAGMA synchronous=FULL")
    return db


_CHILD = """
import os, sqlite3, sys
sys.path.insert(0, "tests")
from test_transactional_simulator_replay import FixtureReplay, buy, connect

class CutConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sql == "COMMIT" and sys.argv[2] == "before":
            if not self.in_transaction:
                raise AssertionError("missing transaction")
            os._exit(83)
        result = super().execute(sql, parameters)
        if sql == "COMMIT" and sys.argv[2] == "after":
            if self.in_transaction:
                raise AssertionError("uncommitted transaction")
            os._exit(84)
        return result

FixtureReplay(connect(sys.argv[1], CutConnection)).execute(
    "refuse", buy("refused", 100))
raise AssertionError("cut not reached")
"""


class TransactionalSimulatorReplayTests(unittest.TestCase):
    def test_refusal_replay_after_commit_cut_and_resource_release(self):
        root = Path(__file__).resolve().parents[1]
        for mode in ("delete", "wal"):
            for cut, exit_code in (("before", 83), ("after", 84)):
                with self.subTest(mode=mode, cut=cut), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "fixture.db"
                    with closing(connect(path)) as db:
                        self.assertEqual(db.execute(
                            "PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                        store = FixtureReplay(db)
                        self.assertTrue(store.execute("hold", buy("hold", 950))["accepted"])
                    child = subprocess.run(
                        [sys.executable, "-c", _CHILD, str(path), cut],
                        cwd=root, capture_output=True, text=True, timeout=20)
                    self.assertEqual(child.returncode, exit_code, child.stderr)
                    with closing(connect(path)) as db:
                        store = FixtureReplay(db)
                        row = db.execute("SELECT receipt FROM fixture_event "
                                         "WHERE operation = 'refuse'").fetchone()
                        self.assertEqual(row is not None, cut == "after")
                        self.assertEqual(store.rebuild().account_snapshot().reserved_cash,
                                         D("95001"))
                        # A pre-commit exit is not proof of refusal. Retry in
                        # the fixture while original resources remain reserved.
                        refusal = store.execute("refuse", buy("refused", 100))
                        self.assertEqual(refusal["reason"], "INSUFFICIENT_CASH")
                        store.execute("release", ["cancel", "paper-00000001"])
                    with closing(connect(path)) as db:
                        store = FixtureReplay(db)
                        self.assertEqual(store.execute("refuse", buy("refused", 100)), refusal)
                        self.assertEqual(store.execute("retry", buy("refused", 100)), refusal)
                        with self.assertRaisesRegex(ValueError, "FIXTURE_OPERATION_CONFLICT"):
                            store.execute("refuse", buy("refused", 101))
                        snap = store.rebuild().account_snapshot()
                        self.assertEqual((snap.cash, snap.reserved_cash),
                                         (D("100000"), D(0)))
                        self.assertEqual(store.rebuild().positions(), ())
                        fresh = store.execute("fresh", buy("fresh", 100))
                        self.assertTrue(fresh["accepted"])
                        self.assertEqual(fresh["broker_order_id"], "paper-00000002")

    def test_two_writers_serialize_resource_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.db"
            with closing(connect(path)) as db:
                FixtureReplay(db)
            gate = Barrier(2)

            def compete(key):
                with closing(connect(path)) as db:
                    store = FixtureReplay(db)
                    gate.wait(timeout=10)
                    return store.execute(key, buy(key, 600))

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(compete, ("a", "b"))
            self.assertEqual(sum(ack["accepted"] for ack in (first, second)), 1)
            self.assertIn("INSUFFICIENT_CASH", {first["reason"], second["reason"]})
            with closing(connect(path)) as db:
                store = FixtureReplay(db)
                snap = store.rebuild().account_snapshot()
                self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                                 (D("100000"), D("60001"), D("39999")))
                self.assertEqual(store.rebuild().positions(), ())
                self.assertEqual(db.execute("SELECT count(*) FROM fixture_event").fetchone(),
                                 (2,))

    def test_sell_refusal_survives_replay_and_later_acquired_shares(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.db"
            sell = ["dispatch", "sell", "SPY", "SELL", 10, "100"]
            with closing(connect(path)) as db:
                store = FixtureReplay(db)
                refusal = store.execute("refuse", sell)
                self.assertEqual(refusal["reason"], "INSUFFICIENT_SHARES")
                store.execute("buy", buy("buy", 10))
                store.execute("fill", ["advance", {"SPY": "100"},
                                       datetime(2026, 11, 30, 15, tzinfo=timezone.utc).isoformat()])
            with closing(connect(path)) as db:
                store = FixtureReplay(db)
                self.assertEqual(store.execute("retry", sell), refusal)
                venue = store.rebuild()
                self.assertEqual(venue.positions()[0].qty, 10)
                snap = venue.account_snapshot()
                self.assertEqual((snap.cash, snap.equity, snap.reserved_cash),
                                 (D("98999"), D("99999"), D(0)))
                self.assertEqual(len(venue.fills("paper-00000001")), 1)
                # A corrupted result must not silently become an input
                # authority; coordinated rewrite remains out of scope.
                db.execute("UPDATE fixture_event SET receipt = '{}' "
                           "WHERE operation = 'refuse'")
                with self.assertRaisesRegex(ValueError, "FIXTURE_HISTORY_MISMATCH"):
                    store.execute("new", buy("new", 1))
                self.assertFalse(db.in_transaction)


    def test_same_operation_concurrent_replay_has_one_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.db"
            with closing(connect(path)) as db:
                FixtureReplay(db)
            gate = Barrier(2)

            def repeat(_):
                with closing(connect(path)) as db:
                    store = FixtureReplay(db)
                    gate.wait(timeout=10)
                    return store.execute("same-operation", buy("same-client", 50))

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(repeat, (0, 1))
            self.assertTrue(first["accepted"])
            self.assertEqual(first, second)
            self.assertEqual(first["reason"], "ACCEPTED")
            with closing(connect(path)) as db:
                store = FixtureReplay(db)
                self.assertEqual(db.execute("SELECT count(*) FROM fixture_event").fetchone(),
                                 (1,))
                with self.assertRaisesRegex(ValueError, "FIXTURE_OPERATION_CONFLICT"):
                    store.execute("same-operation", buy("same-client", 51))
                venue = store.rebuild()
                snap = venue.account_snapshot()
                self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                                 (D("100000"), D("5001"), D("94999")))
                self.assertEqual(len(venue.open_orders()), 1)
                self.assertEqual(venue.positions(), ())
                self.assertEqual(venue.fills(first["broker_order_id"]), ())
                self.assertFalse(db.in_transaction)

    def test_lost_refusal_response_then_resources_change_before_first_retry(self):
        root = Path(__file__).resolve().parents[1]
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "fixture.db"
                with closing(connect(path)) as db:
                    self.assertEqual(db.execute(
                        "PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                    self.assertTrue(FixtureReplay(db).execute(
                        "hold", buy("hold", 950))["accepted"])
                child = subprocess.run(
                    [sys.executable, "-c", _CHILD, str(path), "after"],
                    cwd=root, capture_output=True, text=True, timeout=20)
                self.assertEqual(child.returncode, 84, child.stderr)
                # A different caller changes resources before the first retry
                # of the unacknowledged operation. Never recreate its decision.
                with closing(connect(path)) as db:
                    store = FixtureReplay(db)
                    persisted = db.execute(
                        "SELECT receipt FROM fixture_event WHERE operation = 'refuse'"
                    ).fetchone()
                    self.assertIsNotNone(persisted)
                    store.execute("release", ["cancel", "paper-00000001"])
                    self.assertEqual(store.rebuild().account_snapshot().available_cash,
                                     D("100000"))
                with closing(connect(path)) as db:
                    store = FixtureReplay(db)
                    recovered = store.execute("refuse", buy("refused", 100))
                    self.assertEqual(recovered, json.loads(persisted[0]))
                    self.assertFalse(recovered["accepted"])
                    self.assertEqual(recovered["reason"], "INSUFFICIENT_CASH")
                    self.assertEqual(db.execute(
                        "SELECT count(*) FROM fixture_event").fetchone(), (3,))
                    self.assertEqual(store.rebuild().open_orders(), ())
                    self.assertEqual(store.rebuild().positions(), ())
                    self.assertTrue(store.execute("fresh", buy("fresh", 100))["accepted"])
