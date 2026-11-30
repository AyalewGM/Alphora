"""Synthetic-only verification of bounded local replay, not OMS authorization."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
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
