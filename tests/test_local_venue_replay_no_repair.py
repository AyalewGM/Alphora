"""Rejected lifecycle replays must never repair missing durable receipts."""
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora.broker.base import FillEvent


class VenueReplayNoRepairTests(unittest.TestCase):
    def exercise(self, mode, side, missing):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(db.close)
            self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone()[0],
                             mode.lower())
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            _install_local_venue_events(db)
            _install_local_venue_lifecycle(db)
            venue = _LocalVenueLifecycle(db)
            at = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
            args = dict(event_id="accept", client_order_id="client",
                        session_id="s1", policy_revision="r1", symbol="ABC",
                        side=side, quantity=2, limit_price=D("50"), at=at)
            order = venue.accept(**args)
            fill = FillEvent("fill", order.broker_order_id, "client", "ABC",
                             side, 2, D("49.99"), D(".005"), at)
            terminal = dict(event_id="terminal", kind="FILLED", at=at, fill=fill)
            if missing == "fill":
                self.assertTrue(venue.terminate(order, **terminal))
            db.execute("COMMIT")
            # Legitimate replay is read-only and remains available.
            clean = venue.snapshot()
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(venue.accept(**args), order)
            if missing == "fill":
                self.assertFalse(venue.terminate(order, **terminal))
            db.execute("COMMIT")
            self.assertEqual(venue.snapshot(), clean)
            db.close()

            # Simulate preexisting damage from a connection without FK checks.
            damage = sqlite3.connect(path, isolation_level=None)
            try:
                damage.execute("PRAGMA foreign_keys=OFF")
                table = ("local_venue_fill_v1" if missing == "fill"
                         else "local_venue_order_v1")
                damage.execute("DELETE FROM " + table)
            finally:
                damage.close()

            db = sqlite3.connect(path, isolation_level=None)
            try:
                db.execute("PRAGMA foreign_keys=ON")
                venue = _LocalVenueLifecycle(db)
                saved = venue.snapshot()
                violations = db.execute("PRAGMA foreign_key_check").fetchall()
                self.assertTrue(violations)
                db.execute("BEGIN IMMEDIATE")
                # Even if a caller catches the exception and commits, no
                # synthetic repair or new acknowledgement may be persisted.
                if missing == "fill":
                    with self.assertRaisesRegex(ValueError, "MISSING_COMMITTED_FILL"):
                        venue.terminate(order, **terminal)
                else:
                    with self.assertRaisesRegex(ValueError, "ACCEPT_REPLAY_CONFLICT"):
                        venue.accept(**args)
                provisional = venue.snapshot()
                db.execute("COMMIT")
                self.assertEqual(provisional, saved)
            finally:
                db.close()
            cold = sqlite3.connect(path, isolation_level=None)
            try:
                self.assertEqual(_LocalVenueLifecycle(cold).snapshot(), saved)
                self.assertEqual(cold.execute("PRAGMA foreign_key_check").fetchall(),
                                 violations)
            finally:
                cold.close()

    def test_orphan_terminal_fill_replay_never_repairs(self):
        for mode in ("DELETE", "WAL"):
            for side in ("BUY", "SELL"):
                with self.subTest(mode=mode, side=side):
                    self.exercise(mode, side, "fill")

    def test_orphan_acceptance_replay_never_repairs(self):
        for mode in ("DELETE", "WAL"):
            for side in ("BUY", "SELL"):
                with self.subTest(mode=mode, side=side):
                    self.exercise(mode, side, "order")


if __name__ == "__main__":
    unittest.main()
