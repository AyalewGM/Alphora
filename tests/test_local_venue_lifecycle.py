"""Actual scoped writer lifecycle regressions; no runtime execution."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    LIFECYCLE_TABLES, _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora.broker.base import FillEvent


class LocalVenueLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "venue.sqlite"
        self.reopen()
        self.db.execute("BEGIN IMMEDIATE")
        _install_local_venue_events(self.db)
        _install_local_venue_lifecycle(self.db)
        self.db.execute("COMMIT")
        self.at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)

    def reopen(self):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.venue = _LocalVenueLifecycle(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def writer(self):
        return _scoped_financial_write(
            self.db, {"venue": self.venue.snapshot}, {"venue": LIFECYCLE_TABLES})

    def accept(self, tx, client="a", event="accept-a", side="BUY", session="s1"):
        return tx.apply("venue", self.venue.accept, event_id=event,
                        client_order_id=client, session_id=session,
                        policy_revision="r1", symbol="ABC", side=side,
                        quantity=2, limit_price=D("50"), at=self.at)

    def finish(self, tx, order, kind, event="terminal-a", at=None, fill=None):
        return tx.apply("venue", self.venue.terminate, order,
                        event_id=event, kind=kind, at=at or self.at, fill=fill)

    def test_reopen_allocator_and_exact_acceptance_replay(self):
        with self.writer() as tx:
            first = self.accept(tx)
            self.finish(tx, first, "CANCELLED")
        self.db.close()
        self.reopen()
        with self.writer() as tx:
            self.assertEqual(first, self.accept(tx))
            second = self.accept(tx, "b", "accept-b", "SELL", "s2")
        self.assertEqual(first.broker_order_id, "paper-00000001")
        self.assertEqual(second.broker_order_id, "paper-00000003")
        self.assertEqual([r[0] for r in self.venue.snapshot()[2]], [1, 2, 3])

    def test_full_fill_receipt_and_lifecycle_commit_or_rollback(self):
        with self.writer() as tx:
            order = self.accept(tx)
        fill = FillEvent("receipt-a", order.broker_order_id, "a", "ABC",
                         "BUY", 2, D("49.99"), D(".005"), self.at)
        saved = self.venue.snapshot()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.writer() as tx:
                self.finish(tx, order, "FILLED", fill=fill)
                raise RuntimeError("abort")
        self.assertEqual(saved, self.venue.snapshot())
        with self.writer() as tx:
            self.assertTrue(self.finish(tx, order, "FILLED", fill=fill))
        committed = self.venue.snapshot()
        self.db.close()
        self.reopen()
        with self.writer() as tx:
            self.assertFalse(self.finish(tx, order, "FILLED", fill=fill))
        self.assertEqual(committed, self.venue.snapshot())
        self.assertEqual(committed[2][-1][5], "receipt-a")

    def test_stale_terminal_and_partial_fill_refused(self):
        with self.writer() as tx:
            order = self.accept(tx)
        saved = self.venue.snapshot()
        partial = FillEvent("receipt-a", order.broker_order_id, "a", "ABC",
                            "BUY", 1, D("50"), D(0), self.at)
        for kind, at, fill, error in (
            ("EXPIRED", self.at-timedelta(seconds=1), None, "TRANSITION_CONFLICT"),
            ("FILLED", self.at, partial, "INVALID_LOCAL_FULL_FILL"),
        ):
            with self.assertRaisesRegex(ValueError, error):
                with self.writer() as tx:
                    self.finish(tx, order, kind, at=at, fill=fill)
            self.assertEqual(saved, self.venue.snapshot())
        with self.writer() as tx:
            self.finish(tx, order, "EXPIRED")
        saved = self.venue.snapshot()
        with self.assertRaisesRegex(ValueError, "TRANSITION_CONFLICT"):
            with self.writer() as tx:
                self.finish(tx, order, "CANCELLED", event="different")
        self.assertEqual(saved, self.venue.snapshot())

    def test_conflicting_acceptance_does_not_allocate(self):
        with self.writer() as tx:
            self.accept(tx)
        saved = self.venue.snapshot()
        for kw in ({"side": "SELL"}, {"event": "different"}):
            with self.assertRaises(ValueError):
                with self.writer() as tx:
                    self.accept(tx, **kw)
            self.assertEqual(saved, self.venue.snapshot())
        with self.writer() as tx:
            second = self.accept(tx, "b", "accept-b")
        self.assertEqual(second.broker_order_id, "paper-00000002")


if __name__ == "__main__":
    unittest.main()
