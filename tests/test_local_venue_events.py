"""Actual journal primitives under the existing scoped financial writer."""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D, localcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import (
    VENUE_EVENT_TABLES, _LocalOrderBinding, _LocalVenueEvents,
    _install_local_venue_events,
)
from alphora.broker.base import FillEvent


class LocalVenueEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "journal.sqlite"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("BEGIN IMMEDIATE")
        _install_local_venue_events(self.db)
        self.db.execute("COMMIT")
        self.journal = _LocalVenueEvents(self.db)
        self.order = _LocalOrderBinding("paper-1", "client-1", "session-1",
                                        "revision-1", "ABC", "BUY", 3, D("50"))
        self.event = FillEvent("receipt-1", "paper-1", "client-1", "ABC",
                               "BUY", 1, D("48.99"), D(".005"),
                               datetime(2026, 12, 14, 15, tzinfo=timezone.utc))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def writer(self):
        return _scoped_financial_write(
            self.db, {"venue": self.journal.snapshot},
            {"venue": VENUE_EVENT_TABLES})

    def test_committed_receipt_survives_reopen_and_exact_replay(self):
        with self.writer() as tx:
            self.assertTrue(tx.apply("venue", self.journal.bind_order, self.order))
            with localcontext() as ctx:
                ctx.prec = 3
                self.assertTrue(tx.apply("venue", self.journal.record_fill,
                                         self.order, self.event))
        saved = self.journal.snapshot()
        self.assertEqual(saved[1][0][8:10], ("48.99", "0.005"))
        self.db.close()
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.journal = _LocalVenueEvents(self.db)
        self.assertEqual(saved, self.journal.snapshot())
        equivalent = replace(self.event, fee=D("0.0050"),
                             occurred_at=self.event.occurred_at.astimezone(
                                 timezone(timedelta(hours=-5))))
        with self.writer() as tx:
            self.assertFalse(tx.apply("venue", self.journal.bind_order, self.order))
            self.assertFalse(tx.apply("venue", self.journal.record_fill,
                                      self.order, equivalent))
        self.assertEqual(saved, self.journal.snapshot())

    def test_no_partial_commit_and_no_write_outside_owner(self):
        with self.assertRaisesRegex(ValueError, "OWNER_TRANSACTION_REQUIRED"):
            self.journal.bind_order(self.order)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.writer() as tx:
                tx.apply("venue", self.journal.bind_order, self.order)
                tx.apply("venue", self.journal.record_fill, self.order, self.event)
                raise RuntimeError("abort")
        self.assertEqual(self.journal.snapshot(), ((), ()))

    def test_global_identity_conflict_rolls_back_whole_batch(self):
        with self.writer() as tx:
            tx.apply("venue", self.journal.bind_order, self.order)
            tx.apply("venue", self.journal.record_fill, self.order, self.event)
        saved = self.journal.snapshot()
        other = replace(self.order, broker_order_id="paper-2",
                        client_order_id="client-2", side="SELL", session_id="session-2")
        conflicting = replace(self.event, broker_order_id="paper-2",
                              client_order_id="client-2", side="SELL")
        with self.assertRaisesRegex(ValueError, "FILL_ID_CONFLICT"):
            with self.writer() as tx:
                tx.apply("venue", self.journal.bind_order, other)
                tx.apply("venue", self.journal.record_fill, other, conflicting)
        self.assertEqual(saved, self.journal.snapshot())

    def test_policy_binding_and_quantity_conflicts_preserve_committed_event(self):
        with self.writer() as tx:
            tx.apply("venue", self.journal.bind_order, self.order)
            tx.apply("venue", self.journal.record_fill, self.order, self.event)
        saved = self.journal.snapshot()
        for binding, event, error in (
            (replace(self.order, policy_revision="revision-2"), self.event,
             "UNVERIFIED_LOCAL_VENUE_ORDER"),
            (self.order, replace(self.event, qty=2), "FILL_ID_CONFLICT"),
            (self.order, replace(self.event, fill_id="receipt-2", qty=3),
             "FILL_QUANTITY_CONFLICT"),
            (self.order, replace(self.event, side="SELL"), "EVENT_ORDER_MISMATCH"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                with self.writer() as tx:
                    tx.apply("venue", self.journal.record_fill, binding, event)
            self.assertEqual(saved, self.journal.snapshot())


if __name__ == "__main__":
    unittest.main()
