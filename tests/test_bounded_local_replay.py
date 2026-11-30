"""Synthetic-only verification of bounded local replay, not OMS authorization."""
from concurrent.futures import ThreadPoolExecutor
from decimal import (Decimal as D, Inexact, Rounded, ROUND_UP,
                     getcontext, localcontext)
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest

from alphora.broker.bounded_local_replay import BoundedLocalReplay


def cmd(*parts):
    return json.dumps(list(parts), sort_keys=True, separators=(",", ":"))


def buy(client, qty=50):
    return cmd("dispatch", client, "SPY", "BUY", qty, "100.00")


def store(path, **overrides):
    config = dict(account="fixture-account", generation="generation-1",
                  max_events=4, fee="1.00")
    config.update(overrides)
    return BoundedLocalReplay(path, **config)


class BoundedLocalReplayTests(unittest.TestCase):
    def test_explicit_enrollment_and_restart_bind_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            with self.assertRaises(sqlite3.OperationalError):
                store(path).inspect_fixture()
            self.assertFalse(path.exists())
            first = store(path)
            first.enroll_new()
            ack = first.execute_fixture("buy", buy("client"))
            self.assertTrue(ack["accepted"])
            with self.assertRaises(FileExistsError):
                store(path).enroll_new()
            reopened = store(path)
            self.assertEqual(reopened.execute_fixture("buy", buy("client")), ack)
            snap = reopened.inspect_fixture().account_snapshot()
            self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                             (D("100000"), D("5001"), D("94999")))
            for mismatch in (dict(account="other"), dict(generation="generation-2"),
                             dict(fee="2.00"), dict(max_events=5)):
                with self.subTest(mismatch=mismatch):
                    with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                        store(path, **mismatch).inspect_fixture()
            with self.assertRaisesRegex(ValueError, "REPLAY_OPERATION_CONFLICT"):
                reopened.execute_fixture("buy", buy("client", 51))

    def test_capacity_reserves_cancellation_slots_and_retains_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path, max_events=2)
            s.enroll_new()
            ack = s.execute_fixture("first", buy("first"))
            with self.assertRaisesRegex(ValueError, "REPLAY_CAPACITY"):
                s.execute_fixture("second", buy("second"))
            self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash,
                             D("5001"))
            cancel = cmd("cancel", ack["broker_order_id"])
            receipt = s.execute_fixture("cancel", cancel)
            self.assertEqual(receipt["status"], "CANCELLED")
            reopened = store(path, max_events=2)
            self.assertEqual(reopened.execute_fixture("first", buy("first")), ack)
            self.assertEqual(reopened.execute_fixture("cancel", cancel), receipt)
            with self.assertRaisesRegex(ValueError, "REPLAY_CAPACITY"):
                reopened.execute_fixture("new", buy("new"))
            self.assertEqual(reopened.inspect_fixture().account_snapshot().available_cash,
                             D("100000"))

    def test_concurrent_capacity_race_and_detached_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            store(path, max_events=2).enroll_new()
            gate = Barrier(2)

            def compete(key):
                s = store(path, max_events=2)
                gate.wait(timeout=10)
                try:
                    return s.execute_fixture(key, buy(key))
                except ValueError as exc:
                    if str(exc) != "REPLAY_CAPACITY":
                        raise
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(compete, ("a", "b")))
            accepted = [r for r in results if r is not None]
            self.assertEqual(len(accepted), 1)
            self.assertTrue(accepted[0]["accepted"])
            s = store(path, max_events=2)
            detached = s.inspect_fixture()
            detached.cancel(accepted[0]["broker_order_id"])
            self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash,
                             D("5001"))
            s.execute_fixture("cancel", cmd("cancel", accepted[0]["broker_order_id"]))
            self.assertEqual(s.inspect_fixture().open_orders(), ())

    def test_fill_replay_and_tampered_or_truncated_history(self):
        for damage in ("receipt", "missing", "oversize"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                s = store(path)
                s.enroll_new()
                ack = s.execute_fixture("buy", buy("client"))
                fill = cmd("advance", {"SPY": "100.00"}, "2026-11-30T15:00:00+00:00")
                receipt = s.execute_fixture("fill", fill)
                self.assertEqual(len(receipt), 1)
                s = store(path)
                self.assertEqual(s.execute_fixture("fill", fill), receipt)
                v = s.inspect_fixture()
                self.assertEqual(v.positions()[0].qty, 50)
                self.assertEqual(len(v.fills(ack["broker_order_id"])), 1)
                self.assertEqual(v.account_snapshot().cash, D("94999"))
                with sqlite3.connect(path) as db:
                    if damage == "receipt":
                        db.execute("UPDATE events SET receipt='{}' WHERE seq=2")
                    elif damage == "missing":
                        db.execute("DELETE FROM events WHERE seq=2")
                    else:
                        db.execute("UPDATE events SET receipt=? WHERE seq=2",
                                   ("x" * 65537,))
                with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_"):
                    s.inspect_fixture()
                with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_"):
                    s.execute_fixture("new", buy("new"))

    def test_invalid_payload_does_not_consume_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path, max_events=2)
            s.enroll_new()
            with self.assertRaisesRegex(ValueError, "REPLAY_COMMAND_BOUNDS"):
                s.execute_fixture("bad", "x" * 4097)
            with self.assertRaisesRegex(ValueError, "NONCANONICAL_REPLAY_COMMAND"):
                s.execute_fixture("bad", '["cancel", "unknown"]')
            with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_DECIMAL"):
                s.execute_fixture("bad", cmd("dispatch", "x", "SPY", "BUY", 1, "1e999"))
            self.assertTrue(s.execute_fixture("good", buy("good"))["accepted"])

    def test_decimal_context_is_pinned_on_write_and_reopen(self):
        # The subcent mark must round half-even independently of the
        # caller's precision, exponent limits, rounding mode and traps.
        for hostile_first in (False, True):
            with self.subTest(hostile_first=hostile_first), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                fill = cmd("advance", {"SPY": "99.995"}, "2026-11-30T15:00:00+00:00")
                for first in (True, False):
                    with localcontext() as ctx:
                        hostile = hostile_first if first else not hostile_first
                        if hostile:
                            ctx.prec = 3
                            ctx.rounding = ROUND_UP
                            ctx.Emin, ctx.Emax = -3, 3
                            ctx.traps[Inexact] = ctx.traps[Rounded] = True
                        before = str(getcontext())
                        s = store(path)
                        if first:
                            s.enroll_new()
                            ack = s.execute_fixture("buy", buy("client"))
                            receipt = s.execute_fixture("fill", fill)
                        else:
                            self.assertEqual(s.execute_fixture("buy", buy("client")), ack)
                            self.assertEqual(s.execute_fixture("fill", fill), receipt)
                        v = s.inspect_fixture()
                        self.assertEqual(str(getcontext()), before)
                    # Detached read models are inspected outside the hostile
                    # context; this test covers persistent replay, not all
                    # public methods of the detached simulator.
                    self.assertEqual(len(receipt), 1)
                    self.assertEqual(v.positions()[0].qty, 50)
                    self.assertEqual(v.fills(ack["broker_order_id"])[0].price, D("100.00"))
                    snap = v.account_snapshot()
                    self.assertEqual((snap.cash, snap.reserved_cash, snap.equity),
                                     (D("94999"), D("0"), D("99999")))

    def test_process_death_at_store_commit(self):
        # Terminate a fresh interpreter at the actual SQLite COMMIT boundary,
        # not at a mocked store return. The child changes Decimal context too.
        child = r"""
import os
import sqlite3
import sys
from decimal import getcontext, Inexact, Rounded, ROUND_UP
from alphora.broker.bounded_local_replay import BoundedLocalReplay

path, phase, command = sys.argv[1:]
ctx = getcontext()
ctx.prec = 3
ctx.rounding = ROUND_UP
ctx.Emin, ctx.Emax = -3, 3
ctx.traps[Inexact] = ctx.traps[Rounded] = True
connect = sqlite3.connect

class CrashConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if sql == "COMMIT" and phase == "before":
            os._exit(73)
        result = super().execute(sql, *args, **kwargs)
        if sql == "COMMIT" and phase == "after":
            os._exit(73)
        return result

def crash_connect(*args, **kwargs):
    return connect(*args, factory=CrashConnection, **kwargs)

sqlite3.connect = crash_connect
s = BoundedLocalReplay(path, account="fixture-account",
                       generation="generation-1", max_events=4, fee="1.00")
s.execute_fixture("fill", command)
raise AssertionError("commit termination did not occur")
"""
        for journal in ("DELETE", "WAL"):
            for phase in ("before", "after"):
                with self.subTest(journal=journal, phase=phase), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "venue.db"
                    s = store(path)
                    s.enroll_new()
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                                         journal.lower())
                    ack = s.execute_fixture("buy", buy("client"))
                    fill = cmd("advance", {"SPY": "99.995"}, "2026-11-30T15:00:00+00:00")
                    result = subprocess.run([sys.executable, "-c", child, str(path), phase, fill],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 73, result.stderr)
                    s = store(path)
                    v = s.inspect_fixture()
                    snap = v.account_snapshot()
                    if phase == "before":
                        self.assertEqual((snap.cash, snap.reserved_cash),
                                         (D("100000"), D("5001")))
                        self.assertEqual(v.positions(), ())
                        self.assertEqual(v.fills(ack["broker_order_id"]), ())
                    else:
                        self.assertEqual((snap.cash, snap.reserved_cash),
                                         (D("94999"), D("0")))
                        self.assertEqual(v.positions()[0].qty, 50)
                        self.assertEqual(len(v.fills(ack["broker_order_id"])), 1)
                    with sqlite3.connect(path) as db:
                        expected = 1 if phase == "before" else 2
                        self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone()[0], expected)
                        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], expected)
                    receipt = s.execute_fixture("fill", fill)
                    self.assertEqual(len(receipt), 1)
                    reopened = store(path)
                    self.assertEqual(reopened.execute_fixture("fill", fill), receipt)
                    v = reopened.inspect_fixture()
                    snap = v.account_snapshot()
                    self.assertEqual((snap.cash, snap.reserved_cash, snap.equity),
                                     (D("94999"), D("0"), D("99999")))
                    self.assertEqual(v.positions()[0].qty, 50)
                    self.assertEqual(len(v.fills(ack["broker_order_id"])), 1)
                    self.assertEqual(v.fills(ack["broker_order_id"])[0].price, D("100.00"))
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone()[0], 2)
                        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 2)

    def test_operation_identity_and_history_anchor_corruption_fail_closed(self):
        fill = cmd("advance", {"SPY": "100.00"}, "2026-11-30T15:00:00+00:00")
        for damage in ("operation", "digest", "anchor", "truncate_and_count"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                s = store(path)
                s.enroll_new()
                s.execute_fixture("buy", buy("client"))
                receipt = s.execute_fixture("fill", fill)
                self.assertEqual(store(path).execute_fixture("fill", fill), receipt)
                with sqlite3.connect(path) as db:
                    if damage == "operation":
                        db.execute("UPDATE events SET operation='renamed' WHERE seq=2")
                    elif damage == "digest":
                        db.execute("UPDATE events SET digest=? WHERE seq=2", ("0" * 64,))
                    elif damage == "anchor":
                        db.execute("UPDATE enrollment SET anchor=? WHERE id=1", ("0" * 64,))
                    else:
                        db.execute("DELETE FROM events WHERE seq=2")
                        db.execute("UPDATE enrollment SET n=1 WHERE id=1")
                with sqlite3.connect(path) as db:
                    before = db.execute("SELECT * FROM events ORDER BY seq").fetchall()
                    meta = db.execute("SELECT * FROM enrollment").fetchall()
                for action in (lambda: store(path).inspect_fixture(),
                               lambda: store(path).execute_fixture("fill", fill),
                               lambda: store(path).execute_fixture("new", buy("new"))):
                    with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_"):
                        action()
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT * FROM events ORDER BY seq").fetchall(), before)
                    self.assertEqual(db.execute("SELECT * FROM enrollment").fetchall(), meta)

    def test_v1_enrollment_rejected_without_implicit_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE enrollment (id INTEGER PRIMARY KEY, config TEXT, n INTEGER)")
                old_config = json.dumps(["alphora-local-replay-v1", "fixture-account",
                                         "generation-1", 4, "100000.00", "1.00", "0"],
                                        separators=(",", ":"))
                db.execute("INSERT INTO enrollment VALUES (1, ?, 0)", (old_config,))
            with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                store(path).inspect_fixture()
            with self.assertRaises(FileExistsError):
                store(path).enroll_new()
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT * FROM enrollment").fetchall(),
                                 [(1, old_config, 0)])
