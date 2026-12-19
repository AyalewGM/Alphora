"""Verify a live ledger never follows a relabelled persistent session."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.orders import LedgerIntegrityError, OrderLedger

SESSION = "2026-11-02"
OTHER = "2026-11-03"
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
OID = "a" * 64


class LedgerSessionPinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "orders.sqlite"
        self.ledger = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(self.ledger.close)

    def _relabel(self, session):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE ledger_meta SET value=? WHERE key='session_id'",
                       (session,))
            db.execute("UPDATE orders SET session_id=?", (session,))

    def _snapshot(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(tuple(db.execute("SELECT * FROM " + table + " ORDER BY rowid"))
                         for table in ("ledger_meta", "orders", "order_events",
                                       "order_fills", "sqlite_sequence"))

    def _create(self):
        return self.ledger.create(OID, symbol="SPY", side="BUY", qty=10,
                                  limit_price=D("50"), now=T0)

    def _acked(self):
        self._create()
        self.ledger.mark_sent(OID, now=T0 + timedelta(seconds=1))
        self.ledger.mark_acked(OID, "paper-1", now=T0 + timedelta(seconds=2))

    def _fill(self):
        stamp = T0 + timedelta(seconds=3)
        return self.ledger.record_fill(OID, "f1", 10, D("49"),
                                       fee=D("0.25"), occurred_at=stamp, now=stamp)

    def _reject_unchanged(self, action):
        before = self._snapshot()
        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
            action()
        self.assertEqual(self._snapshot(), before)

    def test_empty_open_ledger_rejects_relabelled_metadata_read(self):
        self._relabel(OTHER)
        self._reject_unchanged(self.ledger.orders)

    def test_empty_open_ledger_rejects_relabelled_metadata_create(self):
        self._relabel(OTHER)
        self._reject_unchanged(self._create)

    def test_open_ledger_rejects_coherent_relabel_read(self):
        self._acked()
        self._relabel(OTHER)
        self._reject_unchanged(self.ledger.orders)

    def test_open_ledger_rejects_coherent_relabel_fill(self):
        self._acked()
        self._relabel(OTHER)
        self._reject_unchanged(self._fill)

    def test_same_session_exact_retry_and_reopen_preserved(self):
        self._acked()
        filled = self._fill()
        before = self._snapshot()
        self.assertEqual(self._fill(), filled)
        self.assertEqual(self._snapshot(), before)
        with closing(OrderLedger(self.path, session_id=SESSION)) as reopened:
            self.assertEqual(reopened.orders(), (filled,))
            self.assertEqual(len(reopened.fills(OID)), 1)
        with self.assertRaisesRegex(ValueError, "LEDGER_REOPEN_MISMATCH"):
            OrderLedger(self.path, session_id=OTHER)
        self.assertEqual(self._snapshot(), before)
