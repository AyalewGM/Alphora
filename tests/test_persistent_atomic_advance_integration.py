"""Combined #120/#125 offline evidence; no OMS or broker authorization."""
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora.broker.base import FillEvent
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.broker.replay_state_witness import replay_state_witness


def cmd(*parts):
    return json.dumps(list(parts), sort_keys=True, separators=(",", ":"))


def journal(path):
    with sqlite3.connect(path) as db:
        return tuple(db.execute(query).fetchall() for query in (
            "SELECT * FROM enrollment",
            "SELECT * FROM events ORDER BY seq",
            "SELECT * FROM segment_seals ORDER BY segment",
        ))


class PersistentAtomicAdvanceTests(unittest.TestCase):
    def test_failed_mixed_batch_at_seal_boundary_then_exact_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.db"

            def store():
                return BoundedLocalReplay(path, account="fixture",
                                          generation="combined",
                                          fee="0.02", max_events=12,
                                          segment_events=5)

            s = store()
            s.enroll_new()
            s.execute_fixture("seed", cmd("dispatch", "seed", "SPY", "BUY", 3, "33.33"))
            first = s.execute_fixture("seed-fill", cmd(
                "advance", {"SPY": "33.33"}, "2026-11-30T15:00:00+00:00"))
            self.assertEqual(len(first), 1)
            sell = s.execute_fixture("sell", cmd("dispatch", "sell", "SPY", "SELL", 1, "33.33"))
            buy = s.execute_fixture("buy", cmd("dispatch", "buy", "QQQ", "BUY", 2, "20"))
            self.assertTrue(sell["accepted"])
            self.assertTrue(buy["accepted"])
            before = replay_state_witness(s.inspect_fixture())
            persisted = journal(path)
            batch = cmd("advance", {"SPY": "33.33", "QQQ": "20"},
                        "2026-11-30T15:01:00+00:00")

            def receipt(*args):
                if args[1] == buy["broker_order_id"]:
                    raise ValueError("INJECTED_SECOND_RECEIPT_FAILURE")
                return FillEvent(*args)

            with patch("alphora.broker.paper.FillEvent", side_effect=receipt):
                with self.assertRaisesRegex(ValueError, "INJECTED_SECOND_RECEIPT_FAILURE"):
                    s.execute_fixture("mixed", batch)

            s = store()
            self.assertEqual(journal(path), persisted)
            self.assertEqual(replay_state_witness(s.inspect_fixture()), before)
            self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash, D("40.02"))
            # A successful in-memory batch must also roll back if the
            # persistent segment seal fails after event insertion.
            with sqlite3.connect(path) as db:
                db.execute("CREATE TRIGGER reject_mixed_seal BEFORE INSERT ON segment_seals "
                           "BEGIN SELECT RAISE(ABORT, 'injected mixed seal failure'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected mixed seal failure"):
                s.execute_fixture("mixed", batch)
            s = store()
            self.assertEqual(journal(path), persisted)
            self.assertEqual(replay_state_witness(s.inspect_fixture()), before)
            self.assertEqual(s.inspect_fixture().account_snapshot().reserved_cash, D("40.02"))
            with sqlite3.connect(path) as db:
                db.execute("DROP TRIGGER reject_mixed_seal")

            result = s.execute_fixture("mixed", batch)
            self.assertEqual([e["broker_order_id"] for e in result],
                             [sell["broker_order_id"], buy["broker_order_id"]])
            s = store()
            venue = s.inspect_fixture()
            self.assertEqual(venue._positions, {"SPY": [2, D("66.67")],
                                                "QQQ": [2, D("40.02")]})
            self.assertEqual(venue.account_snapshot().cash, D("99893.28"))
            self.assertEqual(venue.account_snapshot().reserved_cash, D("0"))
            self.assertEqual(venue.account_snapshot().equity, D("99999.94"))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT n FROM enrollment").fetchone(), (5,))
                self.assertEqual(db.execute("SELECT end_seq FROM segment_seals").fetchall(), [(5,)])
            committed = journal(path)
            self.assertEqual(s.execute_fixture("mixed", batch), result)
            self.assertEqual(journal(path), committed)
