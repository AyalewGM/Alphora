"""Concurrent SQLite evidence for the inert #42 checkpoint, not OMS authority."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from alphora.session_equity import SessionEquityCheckpoint


class SessionEquityConcurrentTests(unittest.TestCase):
    def connect(self, path):
        conn = sqlite3.connect(path, isolation_level=None, timeout=15)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def exercise(self, mode, scenario):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "checkpoint.sqlite")
            db = self.connect(path)
            try:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone()[0],
                                 mode.lower())
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "a" * 64,
                                proven_new_book=True)
                state = store.observe(session_id="2026-11-02", equity=D("105000"),
                                      receipt="b" * 64, expected_revision=0,
                                      reconciled=True, marks_verified=True)
                self.assertEqual(state.revision, 1)
            finally:
                db.close()

            barrier = threading.Barrier(2)

            def worker(action, receipt):
                conn = self.connect(path)
                try:
                    checkpoint = SessionEquityCheckpoint(conn)
                    barrier.wait(timeout=15)
                    try:
                        if action == "halt":
                            return ("ok", checkpoint.halt())
                        return ("ok", checkpoint.rollover(
                            previous_session="2026-11-02", next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt=receipt,
                            expected_revision=1, reconciled=True, zero_pending=True,
                            verified_calendar=True))
                    except ValueError as exc:
                        return ("reject", str(exc))
                finally:
                    conn.close()

            second = ("halt", None) if scenario == "halt" else (
                "rollover", ("c" if scenario == "retry" else "d") * 64)
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(worker, "rollover", "c" * 64)
                other = pool.submit(worker, *second)
                results = [first.result(timeout=40), other.result(timeout=40)]

            # A fresh connection must reconstruct one valid serial history.
            for _ in range(2):
                db = self.connect(path)
                try:
                    checkpoint = SessionEquityCheckpoint(db)
                    final = checkpoint.snapshot()
                    rollovers = db.execute(
                        "SELECT opening_receipt,revision FROM session_equity_rollovers"
                    ).fetchall()
                    halts = db.execute(
                        "SELECT session_id,reason,revision FROM session_equity_halt_events"
                    ).fetchall()
                    if scenario == "halt":
                        self.assertEqual(results[1][0], "ok")
                        self.assertTrue(final.halted)
                        self.assertEqual(halts, [(final.session_id, "MANUAL", final.revision)])
                        if results[0][0] == "reject":
                            self.assertEqual(results[0][1], "PERSISTED_SAFETY_HALT")
                            self.assertEqual(final.session_id, "2026-11-02")
                            self.assertEqual(final.revision, 2)
                            self.assertEqual(rollovers, [])
                        else:
                            self.assertEqual(final.session_id, "2026-11-03")
                            self.assertEqual(final.revision, 3)
                            self.assertEqual(rollovers, [("c" * 64, 2)])
                    else:
                        self.assertFalse(final.halted)
                        self.assertEqual(final.revision, 2)
                        self.assertEqual(final.session_id, "2026-11-03")
                        self.assertEqual(final.opening_equity, D("105000"))
                        self.assertEqual(final.observations, 0)
                        self.assertEqual(rollovers, [(final.opening_receipt, 2)])
                        self.assertEqual(halts, [])
                        if scenario == "retry":
                            self.assertEqual(results, [("ok", final), ("ok", final)])
                        else:
                            self.assertCountEqual(
                                [result[0] for result in results], ["ok", "reject"])
                            self.assertEqual([r[1] for r in results if r[0] == "reject"],
                                             ["CONFLICTING_SESSION_REPLAY"])
                            self.assertEqual([r[1] for r in results if r[0] == "ok"],
                                             [final])
                finally:
                    db.close()

    def test_concurrent_duplicate_and_conflicting_rollovers(self):
        for mode in ("DELETE", "WAL"):
            for scenario in ("retry", "conflict"):
                with self.subTest(mode=mode, scenario=scenario):
                    self.exercise(mode, scenario)

    def test_concurrent_manual_halt_cannot_be_cleared_by_rollover(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                self.exercise(mode, "halt")


if __name__ == "__main__":
    unittest.main()
