"""Offline bounded segment seals; no settlement authorization or compaction."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D, ROUND_UP, localcontext
from threading import Barrier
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

    def test_concurrent_exact_boundary_retry_and_pinned_decimal_context(self):
        # Two independent handles contend for the same boundary operation.
        # Both callers must see the exact receipt; only one event and seal
        # may exist, regardless of the ambient thread Decimal context.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            s = store(path)
            s.enroll_new()
            s.execute_fixture("buy", BUY)
            start = Barrier(2)

            def fill_at_boundary(precision):
                handle = store(path)
                with localcontext() as ctx:
                    ctx.prec = precision
                    ctx.rounding = ROUND_UP
                    start.wait(timeout=10)
                    return handle.execute_fixture("fill", FILL)

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(fill_at_boundary, p) for p in (3, 7)]
                receipts = [future.result(timeout=20) for future in futures]
            self.assertEqual(receipts[0], receipts[1])
            self.assertEqual(len(receipts[0]), 1)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone(), (2,))
                self.assertEqual(db.execute("SELECT seq,operation FROM events ORDER BY seq").fetchall(),
                                 [(1, "buy"), (2, "fill")])
                self.assertEqual(db.execute("SELECT segment,end_seq FROM segment_seals").fetchall(),
                                 [(1, 2)])
            with localcontext() as ctx:
                ctx.prec = 3
                ctx.rounding = ROUND_UP
                s = store(path)
                self.assertEqual(s.execute_fixture("fill", FILL), receipts[0])
                self.assertTrue(s.execute_fixture("sell", SELL)["accepted"])
                exit_receipt = s.execute_fixture("exit", EXIT)
            s = store(path)
            v = s.inspect_fixture()
            self.assertEqual(v._positions["SPY"], [2, D("66.67")])
            self.assertEqual(v.account_snapshot().cash, D("99933.30"))
            self.assertEqual(v.account_snapshot().reserved_cash, D("0"))
            self.assertEqual(s.execute_fixture("exit", EXIT), exit_receipt)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT segment,end_seq FROM segment_seals "
                                            "ORDER BY segment").fetchall(), [(1, 2), (2, 4)])

    def test_enrolled_buy_capacity_rejects_without_mutation_and_allows_exact_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "small.db"
            s = store(path, max_events=3, reserve_exit_capacity=True)
            s.enroll_new()
            before = s.inspect_fixture().account_snapshot()
            with self.assertRaisesRegex(ValueError, "REPLAY_BUY_EXIT_CAPACITY"):
                s.execute_fixture("buy", BUY)
            self.assertEqual(s.inspect_fixture().account_snapshot(), before)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone(), (0,))
            path = Path(tmp) / "exact.db"
            s = store(path, max_events=4, reserve_exit_capacity=True)
            s.enroll_new()
            ack = s.execute_fixture("buy", BUY)
            self.assertTrue(ack["accepted"])
            self.assertEqual(len(s.execute_fixture("fill", FILL)), 1)
            s = store(path, max_events=4, reserve_exit_capacity=True)
            with self.assertRaisesRegex(ValueError, "REPLAY_BUY_EXIT_CAPACITY"):
                s.execute_fixture("extra", cmd("dispatch", "extra", "SPY", "BUY", 1, "33.33"))
            self.assertTrue(s.execute_fixture("sell", cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33"))["accepted"])
            receipt = s.execute_fixture("exit", EXIT)
            self.assertEqual(len(receipt), 1)
            s = store(path, max_events=4, reserve_exit_capacity=True)
            v = s.inspect_fixture()
            self.assertEqual(v.positions(), ())
            self.assertEqual(v.account_snapshot().cash, D("99999.96"))
            self.assertEqual(v.account_snapshot().reserved_cash, D("0"))
            self.assertEqual(s.execute_fixture("buy", BUY), ack)
            self.assertEqual(s.execute_fixture("exit", EXIT), receipt)
            with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                store(path, max_events=4).inspect_fixture()

    def test_mark_only_event_can_consume_enrolled_exit_budget(self):
        # Document a known operational limitation, not a safety guarantee.
        # A mark with no working orders can consume the reserved exit slot.
        mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:01:00+00:00")
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        final_mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
        for cap in (4, 5):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                s = store(path, max_events=cap, reserve_exit_capacity=True)
                s.enroll_new()
                ack = s.execute_fixture("buy", BUY)
                fill = s.execute_fixture("fill", FILL)
                self.assertTrue(ack["accepted"])
                self.assertEqual(len(fill), 1)
                self.assertEqual(s.execute_fixture("mark", mark), [])
                s = store(path, max_events=cap, reserve_exit_capacity=True)
                before = s.inspect_fixture()
                self.assertEqual(before._positions["SPY"], [3, D("100.01")])
                self.assertEqual(before.account_snapshot().cash, D("99899.99"))
                self.assertEqual(before.open_orders(), ())
                if cap == 4:
                    with self.assertRaisesRegex(ValueError, "^REPLAY_CAPACITY$"):
                        s.execute_fixture("sell", sell)
                    s = store(path, max_events=cap, reserve_exit_capacity=True)
                    after = s.inspect_fixture()
                    self.assertEqual(after.account_snapshot(), before.account_snapshot())
                    self.assertEqual(after._positions, before._positions)
                    self.assertEqual(after.open_orders(), ())
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone(), (3,))
                        self.assertEqual(db.execute("SELECT operation FROM events ORDER BY seq").fetchall(),
                                         [("buy",), ("fill",), ("mark",)])
                        self.assertEqual(db.execute("SELECT end_seq FROM segment_seals").fetchall(), [(2,)])
                else:
                    self.assertTrue(s.execute_fixture("sell", sell)["accepted"])
                    receipt = s.execute_fixture("exit", final_mark)
                    self.assertEqual(len(receipt), 1)
                    s = store(path, max_events=cap, reserve_exit_capacity=True)
                    self.assertEqual(s.inspect_fixture().positions(), ())
                    self.assertEqual(s.inspect_fixture().account_snapshot().cash, D("99999.96"))
                    self.assertEqual(s.execute_fixture("exit", final_mark), receipt)
                self.assertEqual(s.execute_fixture("buy", BUY), ack)
                self.assertEqual(s.execute_fixture("fill", FILL), fill)
                self.assertEqual(s.execute_fixture("mark", mark), [])

    def test_idle_mark_policy_preserves_exact_exit_after_restart(self):
        mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:01:00+00:00")
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        final_mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
        for cap in (4, 5):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                config = dict(max_events=cap, reserve_exit_capacity=True,
                              preserve_idle_mark_exit_fixture=True)
                s = store(path, **config)
                s.enroll_new()
                ack = s.execute_fixture("buy", BUY)
                fill = s.execute_fixture("fill", FILL)
                before = s.checkpoint_digest_fixture()
                if cap == 4:
                    with self.assertRaisesRegex(ValueError, "^REPLAY_IDLE_MARK_EXIT_CAPACITY$"):
                        s.execute_fixture("mark", mark)
                    s = store(path, **config)
                    self.assertEqual(s.checkpoint_digest_fixture(), before)
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 2)
                else:
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    s = store(path, **config)
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 3)
                self.assertTrue(s.execute_fixture("sell", sell)["accepted"])
                exit_receipt = s.execute_fixture("exit", final_mark)
                self.assertEqual(len(exit_receipt), 1)
                s = store(path, **config)
                self.assertEqual(s.inspect_fixture().positions(), ())
                self.assertEqual(s.inspect_fixture().account_snapshot().cash, D("99999.96"))
                self.assertEqual(s.execute_fixture("exit", final_mark), exit_receipt)
                self.assertEqual(s.execute_fixture("buy", BUY), ack)
                self.assertEqual(s.execute_fixture("fill", FILL), fill)
                self.assertEqual(s.capacity_checkpoint_fixture()[0], cap)
                with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                    store(path, max_events=cap, reserve_exit_capacity=True).inspect_fixture()

    def test_working_buy_mark_policy_preserves_exit_after_restart(self):
        mark = cmd("advance", {"SPY": "34.00"}, "2026-11-30T14:59:00+00:00")
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        for cap in (4, 5):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                config = dict(max_events=cap, reserve_exit_capacity=True,
                              preserve_idle_mark_exit_fixture=True,
                              preserve_working_buy_mark_exit_fixture=True)
                s = store(path, **config)
                s.enroll_new()
                ack = s.execute_fixture("buy", BUY)
                self.assertTrue(ack["accepted"])
                before = s.checkpoint_digest_fixture()
                if cap == 4:
                    with self.assertRaisesRegex(ValueError,
                                                "^REPLAY_WORKING_BUY_MARK_EXIT_CAPACITY$"):
                        s.execute_fixture("mark", mark)
                    s = store(path, **config)
                    self.assertEqual(s.checkpoint_digest_fixture(), before)
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 1)
                else:
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    s = store(path, **config)
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 2)
                self.assertEqual(len(s.inspect_fixture().open_orders()), 1)
                fill = s.execute_fixture("fill", FILL)
                self.assertEqual(len(fill), 1)
                self.assertTrue(s.execute_fixture("sell", sell)["accepted"])
                exit_receipt = s.execute_fixture("exit", EXIT)
                self.assertEqual(len(exit_receipt), 1)
                s = store(path, **config)
                v = s.inspect_fixture()
                self.assertEqual(v.positions(), ())
                self.assertEqual(v.open_orders(), ())
                self.assertEqual(v.account_snapshot().cash, D("99999.96"))
                self.assertEqual(v.account_snapshot().reserved_cash, D("0"))
                self.assertEqual(s.capacity_checkpoint_fixture()[0], cap)
                self.assertEqual(s.execute_fixture("buy", BUY), ack)
                self.assertEqual(s.execute_fixture("fill", FILL), fill)
                self.assertEqual(s.execute_fixture("exit", EXIT), exit_receipt)
                with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                    store(path, max_events=cap, reserve_exit_capacity=True,
                          preserve_idle_mark_exit_fixture=True).inspect_fixture()

    def test_working_sell_mark_policy_preserves_residual_exit_after_restart(self):
        mark = cmd("advance", {"SPY": "33.00"}, "2026-11-30T15:00:30+00:00")
        sell_rest = cmd("dispatch", "sell-rest", "SPY", "SELL", 2, "33.33")
        final_mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
        for cap in (6, 7):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "venue.db"
                config = dict(max_events=cap, reserve_exit_capacity=True,
                              preserve_idle_mark_exit_fixture=True,
                              preserve_working_buy_mark_exit_fixture=True,
                              preserve_working_sell_mark_exit_fixture=True)
                s = store(path, **config)
                s.enroll_new()
                s.execute_fixture("buy", BUY)
                s.execute_fixture("fill", FILL)
                ack = s.execute_fixture("sell", SELL)
                self.assertTrue(ack["accepted"])
                before = s.checkpoint_digest_fixture()
                if cap == 6:
                    with self.assertRaisesRegex(ValueError,
                                                "^REPLAY_WORKING_SELL_MARK_EXIT_CAPACITY$"):
                        s.execute_fixture("mark", mark)
                    s = store(path, **config)
                    self.assertEqual(s.checkpoint_digest_fixture(), before)
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 3)
                else:
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    s = store(path, **config)
                    self.assertEqual(s.execute_fixture("mark", mark), [])
                    self.assertEqual(s.capacity_checkpoint_fixture()[0], 4)
                self.assertEqual(s.execute_fixture("sell", SELL), ack)
                self.assertEqual(len(s.execute_fixture("exit-one", EXIT)), 1)
                self.assertEqual(s.inspect_fixture().positions()[0].qty, 2)
                self.assertTrue(s.execute_fixture("sell-rest", sell_rest)["accepted"])
                receipt = s.execute_fixture("exit-rest", final_mark)
                self.assertEqual(len(receipt), 1)
                s = store(path, **config)
                v = s.inspect_fixture()
                self.assertEqual(v.positions(), ())
                self.assertEqual(v.open_orders(), ())
                self.assertEqual(v.account_snapshot().cash, D("99999.94"))
                self.assertEqual(v.account_snapshot().reserved_cash, D("0"))
                self.assertEqual(s.capacity_checkpoint_fixture()[0], cap)
                self.assertEqual(s.execute_fixture("exit-rest", final_mark), receipt)
                config["preserve_working_sell_mark_exit_fixture"] = False
                with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                    store(path, **config).inspect_fixture()

    def test_working_sell_mark_policy_allows_fully_covered_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            config = dict(max_events=5, reserve_exit_capacity=True,
                          preserve_idle_mark_exit_fixture=True,
                          preserve_working_buy_mark_exit_fixture=True,
                          preserve_working_sell_mark_exit_fixture=True)
            s = store(path, **config)
            s.enroll_new()
            s.execute_fixture("buy", BUY)
            s.execute_fixture("fill", FILL)
            self.assertTrue(s.execute_fixture("sell", cmd(
                "dispatch", "sell", "SPY", "SELL", 3, "33.33"))["accepted"])
            mark = cmd("advance", {"SPY": "33.00"}, "2026-11-30T15:00:30+00:00")
            self.assertEqual(s.execute_fixture("mark", mark), [])
            s = store(path, **config)
            self.assertEqual(len(s.execute_fixture("exit", EXIT)), 1)
            self.assertEqual(s.inspect_fixture().positions(), ())
            self.assertEqual(s.inspect_fixture().account_snapshot().cash, D("99999.96"))
            self.assertEqual(s.capacity_checkpoint_fixture()[0], 5)

    def test_explicit_capacity_transition_preserves_history_and_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "expand.db"
            config = dict(max_events=4, reserve_exit_capacity=True,
                          capacity_transitions=True)
            s = store(path, **config)
            s.enroll_new()
            ack = s.execute_fixture("buy", BUY)
            fill = s.execute_fixture("fill", FILL)
            mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:01:00+00:00")
            s.execute_fixture("mark", mark)
            with sqlite3.connect(path) as db:
                history = db.execute("SELECT * FROM events ORDER BY seq").fetchall()
                enrollment = db.execute("SELECT config FROM enrollment").fetchone()
                db.execute("CREATE TRIGGER reject_seal BEFORE INSERT ON segment_seals "
                           "BEGIN SELECT RAISE(ABORT, 'transition seal failure'); END")
            n, pin, cap = s.capacity_checkpoint_fixture()
            self.assertEqual((n, cap), (3, 4))
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSITION_PREDECESSOR"):
                s.expand_capacity_fixture("stale", old_capacity=4, new_capacity=6,
                                          expected_anchor="0" * 64)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "transition seal failure"):
                s.expand_capacity_fixture("expand", old_capacity=4, new_capacity=6,
                                          expected_anchor=pin)
            s = store(path, **config)
            self.assertEqual(s.capacity_checkpoint_fixture(), (n, pin, cap))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT * FROM events ORDER BY seq").fetchall(),
                                 history)
                db.execute("DROP TRIGGER reject_seal")
            receipt = s.expand_capacity_fixture("expand", old_capacity=4, new_capacity=6,
                                                expected_anchor=pin)
            self.assertEqual(receipt, dict(old_capacity=4, new_capacity=6,
                                           predecessor=pin, sequence=4))
            s = store(path, **config)
            self.assertEqual(s.capacity_checkpoint_fixture()[::2], (4, 6))
            self.assertEqual(s.execute_fixture("buy", BUY), ack)
            self.assertEqual(s.execute_fixture("fill", FILL), fill)
            self.assertTrue(s.execute_fixture("sell", cmd(
                "dispatch", "sell", "SPY", "SELL", 3, "33.33"))["accepted"])
            exit_cmd = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
            self.assertEqual(len(s.execute_fixture("exit", exit_cmd)), 1)
            s = store(path, **config)
            self.assertEqual(s.inspect_fixture().positions(), ())
            self.assertEqual(s.inspect_fixture().account_snapshot().cash, D("99999.96"))
            self.assertEqual(s.expand_capacity_fixture("expand", old_capacity=4,
                             new_capacity=6, expected_anchor=pin), receipt)
            self.assertEqual(s.capacity_checkpoint_fixture()[::2], (6, 6))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT * FROM events WHERE seq<=3 "
                                            "ORDER BY seq").fetchall(), history)
                self.assertEqual(db.execute("SELECT config FROM enrollment").fetchone(),
                                 enrollment)
                self.assertEqual(db.execute("SELECT end_seq FROM segment_seals "
                                            "ORDER BY end_seq").fetchall(), [(2,), (4,), (6,)])
            with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                store(path, max_events=6, reserve_exit_capacity=True,
                      capacity_transitions=True).inspect_fixture()

    def test_capacity_transition_policy_and_prefix_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.db"
            s = store(path, max_events=2)
            s.enroll_new()
            _, pin, _ = s.capacity_checkpoint_fixture()
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSITIONS_DISABLED"):
                s.expand_capacity_fixture("expand", old_capacity=2, new_capacity=4,
                                          expected_anchor=pin)
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSITION_REQUIRES_EXPLICIT_API"):
                s.execute_fixture("expand", cmd("expand_capacity_v1", 2, 4, pin))
            path = Path(tmp) / "enabled.db"
            s = store(path, max_events=2, capacity_transitions=True)
            s.enroll_new()
            _, pin, _ = s.capacity_checkpoint_fixture()
            s.expand_capacity_fixture("expand", old_capacity=2, new_capacity=4,
                                      expected_anchor=pin)
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSITION_PREDECESSOR"):
                s.expand_capacity_fixture("second", old_capacity=2, new_capacity=5,
                                          expected_anchor=pin)
            with self.assertRaisesRegex(ValueError, "REPLAY_OPERATION_CONFLICT"):
                s.expand_capacity_fixture("expand", old_capacity=2, new_capacity=5,
                                          expected_anchor=pin)
            with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_TRANSITION"):
                s.expand_capacity_fixture("oversize", old_capacity=4, new_capacity=257,
                                          expected_anchor=pin)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE events SET receipt='{}' WHERE seq=1")
            with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_DIGEST"):
                s.inspect_fixture()

    def test_concurrent_capacity_expansion_exact_retry_and_competing_pin(self):
        for identical in (True, False):
            with self.subTest(identical=identical), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "expand-race.db"
                config = dict(max_events=4, reserve_exit_capacity=True,
                              capacity_transitions=True)
                s = store(path, **config)
                s.enroll_new()
                ack = s.execute_fixture("buy", BUY)
                fill = s.execute_fixture("fill", FILL)
                mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:01:00+00:00")
                s.execute_fixture("mark", mark)
                before = s.inspect_fixture().account_snapshot()
                n, pin, cap = s.capacity_checkpoint_fixture()
                self.assertEqual((n, cap), (3, 4))
                start = Barrier(2)

                def expand(operation, limit):
                    handle = store(path, **config)
                    start.wait(timeout=10)
                    try:
                        return handle.expand_capacity_fixture(
                            operation, old_capacity=4, new_capacity=limit,
                            expected_anchor=pin)
                    except ValueError as error:
                        return str(error)

                requests = [("expand-a", 6), ("expand-a", 6) if identical else
                            ("expand-b", 7)]
                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [executor.submit(expand, *request) for request in requests]
                    results = [future.result(timeout=20) for future in futures]
                if identical:
                    self.assertEqual(results[0], results[1])
                    winner = 0
                else:
                    self.assertEqual(results.count("REPLAY_TRANSITION_PREDECESSOR"), 1)
                    winner = next(i for i, value in enumerate(results)
                                  if isinstance(value, dict))
                operation, limit = requests[winner]
                receipt = dict(old_capacity=4, new_capacity=limit,
                               predecessor=pin, sequence=4)
                self.assertEqual(results[winner], receipt)
                s = store(path, **config)
                self.assertEqual(s.capacity_checkpoint_fixture()[::2], (4, limit))
                self.assertEqual(s.inspect_fixture().account_snapshot(), before)
                self.assertEqual(s.execute_fixture("buy", BUY), ack)
                self.assertEqual(s.execute_fixture("fill", FILL), fill)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT seq,operation FROM events "
                                                "ORDER BY seq").fetchall(),
                                     [(1, "buy"), (2, "fill"), (3, "mark"), (4, operation)])
                    self.assertEqual(db.execute("SELECT end_seq FROM segment_seals "
                                                "ORDER BY end_seq").fetchall(), [(2,), (4,)])
                self.assertTrue(s.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "33.33"))["accepted"])
                final_mark = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
                exit_receipt = s.execute_fixture("exit", final_mark)
                self.assertEqual(len(exit_receipt), 1)
                s = store(path, **config)
                self.assertEqual(s.inspect_fixture().positions(), ())
                self.assertEqual(s.inspect_fixture().account_snapshot().cash, D("99999.96"))
                self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash, D("0"))
                self.assertEqual(s.expand_capacity_fixture(
                    operation, old_capacity=4, new_capacity=limit,
                    expected_anchor=pin), receipt)
                self.assertEqual(s.execute_fixture("exit", final_mark), exit_receipt)
                self.assertEqual(s.capacity_checkpoint_fixture()[::2], (6, limit))

    def test_checkpoint_digest_binds_prefix_capacity_and_cold_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.db"
            backup = Path(tmp) / "old.db"
            config = dict(max_events=4, capacity_transitions=True,
                          reserve_exit_capacity=True)
            s = store(path, **config)
            s.enroll_new()
            empty = s.checkpoint_digest_fixture()
            ack = s.execute_fixture("buy", BUY)
            fill = s.execute_fixture("fill", FILL)
            held = s.checkpoint_digest_fixture()
            self.assertNotEqual(empty, held)
            with sqlite3.connect(path) as original, sqlite3.connect(backup) as copy:
                original.backup(copy)
            before = s.inspect_fixture().account_snapshot()
            _, pin, _ = s.capacity_checkpoint_fixture()
            s.expand_capacity_fixture("expand", old_capacity=4,
                                      new_capacity=6, expected_anchor=pin)
            expanded = s.checkpoint_digest_fixture()
            self.assertNotEqual(held, expanded)
            self.assertEqual(s.inspect_fixture().account_snapshot(), before)
            s = store(path, **config)
            with localcontext() as ctx:
                ctx.prec = 3
                ctx.rounding = ROUND_UP
                self.assertEqual(s.checkpoint_digest_fixture(), expanded)
            self.assertEqual(s.execute_fixture("buy", BUY), ack)
            self.assertEqual(s.execute_fixture("fill", FILL), fill)
            self.assertEqual(s.checkpoint_digest_fixture(), expanded)
            # A valid older prefix still opens locally; comparison with
            # separately retained evidence detects the difference.
            self.assertEqual(store(backup, **config).checkpoint_digest_fixture(), held)
            self.assertNotEqual(store(backup, **config).checkpoint_digest_fixture(),
                                expanded)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE events SET receipt='{}' WHERE seq=1")
            with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_DIGEST"):
                s.checkpoint_digest_fixture()

    def test_checkpoint_transaction_binds_commands_and_capacity_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guard-contract.db"
            config = dict(max_events=4, reserve_exit_capacity=True,
                          capacity_transitions=True)
            s = store(path, **config)
            s.enroll_new()
            initial = s.checkpoint_digest_fixture()
            ack = s.execute_fixture("buy", BUY)
            fill = s.execute_fixture("fill", FILL)
            s.execute_fixture("mark", EXIT)
            before = s.checkpoint_digest_fixture()
            _, pin, _ = s.capacity_checkpoint_fixture()
            sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
            exit_cmd = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
            self.assertNotEqual(initial, before)
            with s.transaction() as tx:
                self.assertEqual(tx.checkpoint_digest(), before)
                transition = tx.expand_capacity_fixture(
                    "expand", old_capacity=4, new_capacity=6, expected_anchor=pin)
                self.assertTrue(tx.execute_fixture("sell", sell)["accepted"])
                exit_receipt = tx.execute_fixture("exit", exit_cmd)
                successor = tx.checkpoint_digest()
                self.assertNotEqual(successor, before)
                self.assertEqual(len(exit_receipt), 1)
                # A separate read sees only the previously committed prefix.
                with sqlite3.connect(path) as reader:
                    self.assertEqual(reader.execute("SELECT n FROM enrollment").fetchone(), (3,))
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSACTION_CLOSED"):
                tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("99999.96"))
            with cold.transaction() as retry:
                self.assertEqual(retry.execute_fixture("buy", BUY), ack)
                self.assertEqual(retry.execute_fixture("fill", FILL), fill)
                self.assertEqual(retry.expand_capacity_fixture(
                    "expand", old_capacity=4, new_capacity=6, expected_anchor=pin), transition)
                self.assertEqual(retry.execute_fixture("exit", exit_cmd), exit_receipt)
                self.assertEqual(retry.checkpoint_digest(), successor)

    def test_checkpoint_transaction_poison_rolls_back_swallowed_seal_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "poison.db"
            s = store(path)
            s.enroll_new()
            before = s.checkpoint_digest_fixture()
            with sqlite3.connect(path) as db:
                db.execute("CREATE TRIGGER reject_seal BEFORE INSERT ON segment_seals "
                           "BEGIN SELECT RAISE(ABORT, 'injected seal failure'); END")
            with self.assertRaisesRegex(ValueError, "REPLAY_TRANSACTION_FAILED"):
                with s.transaction() as tx:
                    tx.execute_fixture("buy", BUY)
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "injected seal failure"):
                        tx.execute_fixture("fill", FILL)
                    with self.assertRaisesRegex(ValueError, "REPLAY_TRANSACTION_FAILED"):
                        tx.checkpoint_digest()
            cold = store(path)
            self.assertEqual(cold.checkpoint_digest_fixture(), before)
            self.assertEqual(cold.inspect_fixture().open_orders(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("100000.00"))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT count(*) FROM segment_seals").fetchone(), (0,))
                db.execute("DROP TRIGGER reject_seal")
            with cold.transaction() as tx:
                self.assertTrue(tx.execute_fixture("buy", BUY)["accepted"])
                self.assertEqual(len(tx.execute_fixture("fill", FILL)), 1)
                successor = tx.checkpoint_digest()
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
