"""Composed evidence persistence tests; not an installed venue recovery test."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import (
    VENUE_EVENT_TABLES, _LocalOrderBinding, _LocalVenueEvents,
    _install_local_venue_events,
)
from alphora.broker._local_venue_quarantine import (
    QUARANTINE_TABLES, _LocalVenueQuarantine, _install_local_venue_quarantine,
)
from alphora.broker.base import FillEvent


class LocalVenueEvidenceCompositionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "evidence.sqlite"
        self.at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _install_local_venue_events(db)
            _install_local_venue_quarantine(db)
            db.execute("COMMIT")
        db.close()

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def writer(self, db, venue, quarantine):
        return _scoped_financial_write(
            db, {"venue": venue.snapshot, "quarantine": quarantine.snapshot},
            {"venue": VENUE_EVENT_TABLES, "quarantine": QUARANTINE_TABLES})

    def test_conflicting_receipt_rollback_then_separate_capture(self):
        db = self.connect()
        self.addCleanup(db.close)
        venue = _LocalVenueEvents(db)
        quarantine = _LocalVenueQuarantine(db)
        order = _LocalOrderBinding("paper-a", "client-a", "session-a",
                                   "policy-a", "ABC", "BUY", 3, Decimal("50"))
        fill = FillEvent("receipt-a", "paper-a", "client-a", "ABC", "BUY",
                         1, Decimal("48.99"), Decimal(".005"), self.at)
        with self.writer(db, venue, quarantine) as tx:
            tx.apply("venue", venue.bind_order, order)
            tx.apply("venue", venue.record_fill, order, fill)
        saved = venue.snapshot()
        other = replace(order, broker_order_id="paper-b",
                        client_order_id="client-b", side="SELL")
        conflict = replace(fill, broker_order_id="paper-b",
                           client_order_id="client-b", side="SELL")
        # Synthetic opaque input, not a canonical adapter serialization.
        envelope = b"receipt-a\x00paper-b\xff"
        with self.assertRaisesRegex(ValueError, "FILL_ID_CONFLICT"):
            with self.writer(db, venue, quarantine) as tx:
                tx.apply("venue", venue.bind_order, other)
                tx.apply("venue", venue.record_fill, other, conflict)
        self.assertFalse(db.in_transaction)
        self.assertEqual(venue.snapshot(), saved)
        self.assertEqual(quarantine.snapshot(), ())
        fields = dict(capture_id="capture-a", captured_at=self.at,
                      envelope_format="test-v1", reason="CONFLICT",
                      payload=envelope)
        with self.writer(db, venue, quarantine) as tx:
            self.assertTrue(tx.apply("quarantine", quarantine.record, **fields))
        with self.writer(db, venue, quarantine) as tx:
            self.assertFalse(tx.apply("quarantine", quarantine.record, **fields))
        cold = self.connect()
        try:
            self.assertEqual(_LocalVenueEvents(cold).snapshot(), saved)
            rows = _LocalVenueQuarantine(cold).snapshot()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][5], envelope)
        finally:
            cold.close()

    def test_capacity_failure_poisons_composed_writer_even_if_caught(self):
        db = self.connect()
        self.addCleanup(db.close)
        venue = _LocalVenueEvents(db)
        quarantine = _LocalVenueQuarantine(db, budget=(1, 4, 4))
        fields = dict(capture_id="capture-a", captured_at=self.at,
                      envelope_format="test-v1", reason="UNVERIFIED",
                      payload=b"abcd")
        with self.writer(db, venue, quarantine) as tx:
            self.assertTrue(tx.apply("quarantine", quarantine.record, **fields))
        saved = quarantine.snapshot()
        order = _LocalOrderBinding("paper-a", "client-a", "session-a",
                                   "policy-a", "ABC", "BUY", 1, Decimal("50"))
        # A caught capacity error cannot commit an earlier provisional
        # venue mutation or erase previously committed opaque evidence.
        with self.assertRaisesRegex(RuntimeError, "FINANCIAL_TRANSACTION_UNUSABLE"):
            with self.writer(db, venue, quarantine) as tx:
                self.assertTrue(tx.apply("venue", venue.bind_order, order))
                with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
                    tx.apply("quarantine", quarantine.record,
                             **dict(fields, capture_id="capture-b", payload=b""))
        self.assertFalse(db.in_transaction)
        self.assertEqual(venue.snapshot(), ((), ()))
        self.assertEqual(quarantine.snapshot(), saved)
        cold = self.connect()
        try:
            self.assertEqual(_LocalVenueEvents(cold).snapshot(), ((), ()))
            q = _LocalVenueQuarantine(cold, budget=(1, 4, 4))
            self.assertEqual(q.snapshot(), saved)
            with self.writer(cold, _LocalVenueEvents(cold), q) as tx:
                self.assertFalse(tx.apply("quarantine", q.record, **fields))
            self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(),
                             ("ok",))
        finally:
            cold.close()

    def test_capture_survives_abrupt_exit_only_after_commit(self):
        child = r"""
import os
import sqlite3
import sys
from datetime import datetime, timezone
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import VENUE_EVENT_TABLES, _LocalVenueEvents
from alphora.broker._local_venue_quarantine import QUARANTINE_TABLES, _LocalVenueQuarantine
db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=10)
db.execute("PRAGMA foreign_keys=ON")
db.execute("PRAGMA synchronous=FULL")
venue = _LocalVenueEvents(db)
q = _LocalVenueQuarantine(db)
with _scoped_financial_write(
    db, {"venue": venue.snapshot, "quarantine": q.snapshot},
    {"venue": VENUE_EVENT_TABLES, "quarantine": QUARANTINE_TABLES}
) as tx:
    assert tx.apply("quarantine", q.record, capture_id=sys.argv[2],
                    captured_at=datetime(2026, 12, 14, 15, tzinfo=timezone.utc),
                    envelope_format="test-v1", reason="UNVERIFIED",
                    payload=b"\x00\xff")
    if sys.argv[3] == "before":
        os._exit(19)
os._exit(19)
"""
        for mode in ("before", "after"):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, "-c", child, str(self.path), mode, mode],
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 19, result.stderr)
                db = self.connect()
                try:
                    self.assertEqual(_LocalVenueEvents(db).snapshot(), ((), ()))
                    rows = _LocalVenueQuarantine(db).snapshot()
                    self.assertEqual([r[0] for r in rows],
                                     [] if mode == "before" else ["after"])
                    if rows:
                        self.assertEqual(rows[0][5], b"\x00\xff")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(),
                                     ("ok",))
                finally:
                    db.close()


if __name__ == "__main__":
    unittest.main()
