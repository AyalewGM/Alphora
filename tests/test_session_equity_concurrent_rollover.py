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


    def test_forced_halt_rollover_serializations(self):
        """Hold the first real checkpoint write uncommitted, force BUSY,
        then retry the second real operation after commit; no timing guesses.
        """
        for mode in ("DELETE", "WAL"):
            for first_action in ("halt", "rollover"):
                with self.subTest(mode=mode, first=first_action):
                    self.exercise_forced_order(mode, first_action)

    def exercise_forced_order(self, mode, first_action):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "checkpoint.sqlite")
            first_db = self.connect(path)
            second_db = None
            try:
                self.assertEqual(first_db.execute(
                    "PRAGMA journal_mode=" + mode).fetchone()[0], mode.lower())
                first = SessionEquityCheckpoint(first_db)
                first.bootstrap("2026-11-02", D("100000"), "a" * 64,
                                proven_new_book=True)
                initial = first.observe(session_id="2026-11-02",
                                        equity=D("105000"), receipt="b" * 64,
                                        expected_revision=0, reconciled=True,
                                        marks_verified=True)
                self.assertEqual(initial.revision, 1)
                second_db = self.connect(path)
                second_db.execute("PRAGMA busy_timeout=0")
                second = SessionEquityCheckpoint(second_db)

                def rollover(store):
                    return store.rollover(
                        previous_session="2026-11-02", next_session="2026-11-03",
                        opening_equity=D("105000"), opening_receipt="c" * 64,
                        expected_revision=1, reconciled=True, zero_pending=True,
                        verified_calendar=True)

                # Exercise the actual checkpoint's documented outer-transaction
                # path, not an imitation of the SQL state transitions.
                first_db.execute("BEGIN IMMEDIATE")
                if first_action == "halt":
                    first_result = first.halt()
                    contender = lambda: rollover(second)
                else:
                    first_result = rollover(first)
                    contender = second.halt
                self.assertEqual(first_result.revision, 2)
                self.assertTrue(first_db.in_transaction)
                with self.assertRaises(sqlite3.OperationalError) as busy:
                    contender()
                self.assertEqual(busy.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertFalse(second_db.in_transaction)
                first_db.execute("COMMIT")
                if first_action == "halt":
                    with self.assertRaisesRegex(ValueError, "^PERSISTED_SAFETY_HALT$"):
                        contender()
                    expected_session, expected_revision = "2026-11-02", 2
                    expected_rollovers = []
                else:
                    self.assertTrue(contender().halted)
                    expected_session, expected_revision = "2026-11-03", 3
                    expected_rollovers = [("c" * 64, 2)]
                self.assertFalse(second_db.in_transaction)
            finally:
                if second_db is not None:
                    second_db.close()
                first_db.close()

            for _ in range(2):
                db = self.connect(path)
                try:
                    store = SessionEquityCheckpoint(db)
                    final = store.snapshot()
                    self.assertTrue(final.halted)
                    self.assertEqual(final.session_id, expected_session)
                    self.assertEqual(final.revision, expected_revision)
                    self.assertEqual(store.halt(), final)
                    if first_action == "halt":
                        with self.assertRaisesRegex(
                                ValueError, "^PERSISTED_SAFETY_HALT$"):
                            rollover(store)
                    else:
                        # Exact historical replay may return the active state,
                        # but it must never remove the subsequent manual halt.
                        self.assertEqual(rollover(store), final)
                    self.assertEqual(store.snapshot(), final)
                    self.assertEqual(db.execute(
                        "SELECT opening_receipt,revision FROM session_equity_rollovers"
                    ).fetchall(), expected_rollovers)
                    self.assertEqual(db.execute(
                        "SELECT session_id,reason,revision FROM session_equity_halt_events"
                    ).fetchall(), [(expected_session, "MANUAL", expected_revision)])
                finally:
                    db.close()


if __name__ == "__main__":
    unittest.main()
