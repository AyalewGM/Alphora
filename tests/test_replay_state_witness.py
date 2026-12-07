"""Synthetic replay witness equivalence; not checkpoint restoration."""
from decimal import Decimal as D
import json
from pathlib import Path
import tempfile
import unittest

from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.broker.replay_state_witness import replay_state_witness


def command(*parts):
    return json.dumps(list(parts), sort_keys=True, separators=(",", ":"))


class ReplayStateWitnessTests(unittest.TestCase):
    def test_exact_basis_receipts_refusals_and_allocator_survive_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            config = dict(account="fixture", generation="g1",
                          max_events=16, fee="0.02")
            store = BoundedLocalReplay(path, **config)
            store.enroll_new()
            def execute(key, *parts):
                return store.execute_fixture(key, command(*parts))
            refused = execute("refuse", "dispatch", "refused", "SPY",
                              "SELL", 1, "33.33")
            self.assertFalse(refused["accepted"])
            buy = execute("buy", "dispatch", "buy", "SPY", "BUY", 3, "33.33")
            first = execute("fill-buy", "advance", {"SPY": "33.33"},
                            "2026-11-30T15:00:00+00:00")
            before = store.inspect_fixture()
            witness = replay_state_witness(before)
            decoded = json.loads(witness)
            self.assertEqual(D(decoded["positions_exact"]["SPY"][1]), D("100.01"))
            self.assertEqual(before.positions()[0].qty, 3)
            self.assertEqual(D(decoded["session_open_equity"]), D("100000"))
            self.assertEqual(decoded["next_order_number"], 2)
            self.assertIn("refused", decoded["refused"])
            self.assertEqual(len(decoded["fills"][buy["broker_order_id"]]), 1)
            self.assertEqual(decoded["latest_advance_at"], "2026-11-30T15:00:00+00:00")
            store = BoundedLocalReplay(path, **config)
            self.assertEqual(replay_state_witness(store.inspect_fixture()), witness)
            self.assertEqual(execute("fill-buy", "advance", {"SPY": "33.33"},
                                     "2026-11-30T15:00:00+00:00"), first)
            self.assertEqual(execute("refuse-again", "dispatch", "refused", "SPY",
                                     "SELL", 1, "33.33"), refused)
            sell = execute("sell", "dispatch", "sell", "SPY", "SELL", 1, "33.33")
            pending = json.loads(replay_state_witness(store.inspect_fixture()))
            self.assertEqual(pending["reserved_shares"], {"SPY": 1})
            self.assertEqual(pending["next_order_number"], 3)
            self.assertEqual(sell["broker_order_id"], "paper-00000002")
            execute("fill-sell", "advance", {"SPY": "33.33"},
                    "2026-11-30T15:01:00+00:00")
            after = store.inspect_fixture()
            final = replay_state_witness(after)
            state = json.loads(final)
            self.assertEqual(state["positions_exact"]["SPY"][0], 2)
            self.assertEqual(D(state["positions_exact"]["SPY"][1]), D("66.67"))
            self.assertEqual(D(state["cash"]), D("99933.30"))
            self.assertEqual(state["reserved_shares"], {})
            self.assertEqual(replay_state_witness(
                BoundedLocalReplay(path, **config).inspect_fixture()), final)
            # A lossy internal reconstruction must not compare equal even
            # when the rounded public position view remains unchanged.
            before._positions["SPY"][1] = D("100.02")
            self.assertNotEqual(replay_state_witness(before), witness)
            # Advancing without a fresh SPY mark is reflected in evidence;
            # stale marks must not be normalized away on restart.
            execute("stale", "advance", {}, "2026-11-30T15:02:00+00:00")
            stale = store.inspect_fixture()
            with self.assertRaisesRegex(ValueError, "UNVERIFIED_OR_STALE_MARK"):
                stale.account_snapshot()
            stale_witness = replay_state_witness(stale)
            self.assertNotEqual(stale_witness, final)
            self.assertEqual(replay_state_witness(
                BoundedLocalReplay(path, **config).inspect_fixture()), stale_witness)
