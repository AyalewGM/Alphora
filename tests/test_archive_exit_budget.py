"""Bounded full-fill archive headroom; no runtime or authenticated trust claim."""
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_session_authority_checkpoint_admission import Gate
from test_replay_segment_seals import store, cmd, BUY, FILL, EXIT


class ArchiveExitBudgetTests(unittest.TestCase):
    def test_archive_budget_refusal_allows_full_exit_and_cold_retry(self):
        # Scale the total-history ceiling down for a fast integration regression.
        # This is the same production predicate, not a 1024-row execution.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            initial = replay.checkpoint_digest_fixture()
            gate = Gate(Path(root) / "gate.db", authority, initial=initial)
            with replay.guarded_transaction_fixture(gate) as tx:
                ack = tx.execute_fixture("buy", BUY)
                fill = tx.execute_fixture("fill", FILL)
                for i in range(4):
                    tx.execute_fixture("mark-%d" % i, EXIT)
                predecessor = tx.checkpoint_digest()
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 6)
            with replay.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), predecessor)
                self.assertEqual(tx.try_execute_archive_fixture("buy", BUY),
                                 (True, ack))
            self.assertEqual(gate.state(), (2, predecessor, None))
            cold = store(path, **config)
            sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
            close = cmd("advance", {"SPY": "33.33"},
                        "2026-11-30T15:02:00+00:00")
            with cold.guarded_transaction_fixture(gate) as tx:
                admitted, receipt = tx.try_execute_archive_fixture("sell", sell)
                self.assertTrue(admitted and receipt["accepted"])
                # A mark with no fill cannot consume the last terminal slot.
                self.assertEqual(tx.try_execute_archive_fixture(
                    "no-fill", cmd("advance", {"SPY": "30.00"},
                                   "2026-11-30T15:01:00+00:00")), (False, None))
                admitted, result = tx.try_execute_archive_fixture("exit", close)
                self.assertTrue(admitted)
                self.assertEqual(len(result), 1)
                successor = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 8)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash,
                             D("99999.96"))
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("fill", FILL),
                                 (True, fill))
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), successor)
            self.assertEqual(gate.state(), (4, successor, None))

    def test_pending_buy_reserves_future_holding_and_terminal_slot(self):
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 4):
            authority = "a" * 64
            replay = store(Path(root) / "venue.db", max_events=8,
                           guarded_authority=authority, archive_sealed_fixture=True,
                           reserve_archive_exit_fixture=True)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                pin = tx.checkpoint_digest()
                self.assertEqual(tx.try_execute_archive_fixture(
                    "unrelated", cmd("advance", {}, "2026-11-30T15:00:00+00:00")),
                    (False, None))
                self.assertEqual(tx.checkpoint_digest(), pin)
                self.assertTrue(tx.try_execute_archive_fixture("fill", FILL)[0])
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 2)
            self.assertEqual(replay.inspect_fixture().positions()[0].qty, 3)
