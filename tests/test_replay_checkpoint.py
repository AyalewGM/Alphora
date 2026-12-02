"""Pinned bounded fixture recovery; no execution authorization."""
from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import tempfile
import unittest

from alphora.broker.base import DispatchRequest
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.broker.replay_checkpoint import (
    capture_fixture_checkpoint, restore_fixture_checkpoint,
)
from alphora.broker.replay_state_witness import replay_state_witness


def command(*parts):
    return json.dumps(list(parts), sort_keys=True, separators=(",", ":"))


class ReplayCheckpointTests(unittest.TestCase):
    def test_pinned_recovery_exact_basis_and_detached_continuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.db"
            config = dict(account="fixture", generation="g1", fee="0.02")
            store = BoundedLocalReplay(path, **config)
            store.enroll_new()
            store.execute_fixture("buy", command("dispatch", "buy",
                                  "SPY", "BUY", 3, "33.33"))
            fill_command = command("advance", {"SPY": "33.33"},
                                   "2026-11-30T15:00:00+00:00")
            receipt = store.execute_fixture("fill", fill_command)
            pinned = capture_fixture_checkpoint(store, segment_id="segment-1")
            reopened = BoundedLocalReplay(path, **config)
            recovered = restore_fixture_checkpoint(
                reopened, segment_id="segment-1", expected_digest=pinned)
            self.assertEqual(replay_state_witness(recovered),
                             replay_state_witness(store.inspect_fixture()))
            self.assertEqual(recovered._positions["SPY"], [3, D("100.01")])
            self.assertEqual(reopened.execute_fixture("fill", fill_command), receipt)
            # Detached continuation tests allocator and exact accounting only.
            ack = recovered.dispatch(DispatchRequest("SPY", "SELL", 1, D("33.33")),
                                     client_order_id="sell")
            self.assertTrue(ack.accepted)
            self.assertEqual(ack.broker_order_id, "paper-00000002")
            recovered.advance({"SPY": D("33.33")},
                              at=datetime(2026, 11, 30, 15, 1, tzinfo=timezone.utc))
            self.assertEqual(recovered._positions["SPY"], [2, D("66.67")])
            self.assertEqual(recovered.account_snapshot().cash, D("99933.30"))
            self.assertEqual(capture_fixture_checkpoint(reopened,
                             segment_id="segment-1"), pinned)
            self.assertEqual(reopened.inspect_fixture()._positions["SPY"],
                             [3, D("100.01")])

    def test_identity_prefix_scope_and_malformed_digest_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dict(account="fixture", generation="g1")
            stores = [BoundedLocalReplay(Path(tmp) / name, **config)
                      for name in ("a.db", "b.db")]
            for store in stores:
                store.enroll_new()
            a, b = stores
            raw = command("advance", {}, "2026-11-30T15:00:00+00:00")
            a.execute_fixture("op-a", raw)
            b.execute_fixture("op-b", raw)
            self.assertEqual(replay_state_witness(a.inspect_fixture()),
                             replay_state_witness(b.inspect_fixture()))
            pin = capture_fixture_checkpoint(a, segment_id="one")
            for store, label in ((b, "one"), (a, "two")):
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_MISMATCH"):
                    restore_fixture_checkpoint(store, segment_id=label,
                                               expected_digest=pin)
            other = BoundedLocalReplay(Path(tmp) / "other.db",
                                       account="other", generation="g1")
            other.enroll_new()
            other.execute_fixture("op-a", raw)
            with self.assertRaisesRegex(ValueError, "CHECKPOINT_MISMATCH"):
                restore_fixture_checkpoint(other, segment_id="one",
                                           expected_digest=pin)
            for invalid in (None, "", "x" * 64, "A" * 64, "0" * 65):
                with self.assertRaisesRegex(ValueError, "INVALID_CHECKPOINT_DIGEST"):
                    restore_fixture_checkpoint(a, segment_id="one",
                                               expected_digest=invalid)
            a.execute_fixture("new", command("advance", {},
                              "2026-11-30T15:01:00+00:00"))
            with self.assertRaisesRegex(ValueError, "CHECKPOINT_MISMATCH"):
                restore_fixture_checkpoint(a, segment_id="one", expected_digest=pin)
