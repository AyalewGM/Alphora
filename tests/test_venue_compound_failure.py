"""Fault injection at the compound venue-write boundary (synthetic only)."""
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    LIFECYCLE_TABLES, _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora.broker.base import FillEvent


class VenueCompoundFailureTests(unittest.TestCase):
    def _exercise(self, mode, side, phase):
        at = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.sqlite"

            def connect():
                db = sqlite3.connect(path, isolation_level=None)
                db.execute("PRAGMA foreign_keys=ON")
                self.assertEqual(db.execute(
                    "PRAGMA journal_mode=" + mode).fetchone()[0], mode.lower())
                return db

            db = connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                _install_local_venue_events(db)
                _install_local_venue_lifecycle(db)
                db.execute("COMMIT")
                venue = _LocalVenueLifecycle(db)

                def writer():
                    return _scoped_financial_write(
                        db, {"venue": venue.snapshot}, {"venue": LIFECYCLE_TABLES})

                def accept(tx):
                    return tx.apply(
                        "venue", venue.accept, event_id="accept-a",
                        client_order_id="a", session_id="s1", policy_revision="r1",
                        symbol="ABC", side=side, quantity=2, limit_price=D(50),
                        at=at)

                if phase == "fill":
                    with writer() as tx:
                        binding = accept(tx)
                    fill = FillEvent("fill-a", binding.broker_order_id, "a",
                                     "ABC", side, 2, D(50), D(1), at)

                    def perform(tx):
                        return tx.apply("venue", venue.terminate, binding,
                                        event_id="terminal-a", kind="FILLED",
                                        at=at, fill=fill)
                else:
                    perform = accept

                before = venue.snapshot()

                def cut_before_event(row):
                    # Establish that the first leg really wrote within this
                    # transaction, not merely that validation raised early.
                    current = venue.snapshot()
                    self.assertEqual(current[2], before[2])
                    if phase == "accept":
                        self.assertEqual(len(current[0]), len(before[0]) + 1)
                        self.assertEqual(current[1], before[1])
                    else:
                        self.assertEqual(current[0], before[0])
                        self.assertEqual(len(current[1]), len(before[1]) + 1)
                    raise RuntimeError("injected before lifecycle append")

                with self.assertRaises(FinancialTransactionError):
                    with writer() as tx:
                        with patch.object(venue, "_append",
                                          side_effect=cut_before_event) as cut:
                            with self.assertRaisesRegex(
                                    RuntimeError, "injected before lifecycle append"):
                                perform(tx)
                            cut.assert_called_once()
                        # Deliberately catch the primitive's exception, then
                        # attempt to leave the owner normally. It must refuse
                        # commit even if the caller thinks it handled the error.
                self.assertFalse(db.in_transaction)
                self.assertEqual(venue.snapshot(), before)
                db.close()
                db = connect()
                venue = _LocalVenueLifecycle(db)
                self.assertEqual(venue.snapshot(), before)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                with writer() as tx:
                    result = perform(tx)
                committed = venue.snapshot()
                self.assertEqual(len(committed[2]), len(before[2]) + 1)
                self.assertEqual(committed[2][-1][0], len(before[2]) + 1)
                with writer() as tx:
                    replay = perform(tx)
                self.assertEqual(venue.snapshot(), committed)
                if phase == "accept":
                    self.assertEqual(result, replay)
                else:
                    self.assertIs(result, True)
                    self.assertIs(replay, False)
            finally:
                db.close()

    def test_caught_acceptance_failure_poison_rolls_back(self):
        for mode in ("DELETE", "WAL"):
            for side in ("BUY", "SELL"):
                with self.subTest(mode=mode, side=side):
                    self._exercise(mode, side, "accept")

    def test_caught_fill_failure_poison_rolls_back(self):
        for mode in ("DELETE", "WAL"):
            for side in ("BUY", "SELL"):
                with self.subTest(mode=mode, side=side):
                    self._exercise(mode, side, "fill")
