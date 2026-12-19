"""Exact positive ACK replay cannot rewind a recovered paper order."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora.orders import LedgerIntegrityError, OrderLedger

NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
KEY = "a" * 64


class LatePositiveAckTests(unittest.TestCase):
    def test_late_ack_preserves_recovered_state_and_audit(self):
        for target in ("ACKED", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING",
                       "CANCELLED", "EXPIRED", "REJECTED"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "orders.sqlite"
                first = OrderLedger(path, session_id="2026-11-02")
                second = OrderLedger(path, session_id="2026-11-02")
                try:
                    first.create(KEY, symbol="SPY", side="BUY", qty=100,
                                 limit_price=D("50"), stop_price=D("48"), now=NOW)
                    first.mark_sent(KEY, now=NOW)
                    second.mark_acked(KEY, "paper-1", now=NOW)
                    if target in ("PARTIALLY_FILLED", "FILLED"):
                        second.record_fill(KEY, "fill-1", 100 if target == "FILLED" else 40,
                                           D("49"), occurred_at=NOW, now=NOW)
                    if target in ("CANCEL_PENDING", "CANCELLED"):
                        second.request_cancel(KEY, now=NOW)
                    if target == "CANCELLED":
                        second.mark_cancelled(KEY, now=NOW)
                    if target == "EXPIRED":
                        second.mark_expired(KEY, now=NOW)
                    if target == "REJECTED":
                        second.mark_rejected(KEY, "VENUE_REJECTED", now=NOW)
                    before = second.get(KEY)
                    self.assertEqual(before.status, target)
                    with sqlite3.connect(path) as db:
                        events = db.execute("SELECT * FROM order_events ORDER BY sequence").fetchall()
                    self.assertEqual(first.mark_acked(KEY, "paper-1",
                                                     now=NOW + timedelta(seconds=1)), before)
                    with self.assertRaisesRegex(ValueError, "^CONFLICTING_BROKER_ACK$"):
                        first.mark_acked(KEY, "paper-2", now=NOW)
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute("SELECT * FROM order_events ORDER BY sequence").fetchall(), events)
                finally:
                    first.close()
                    second.close()
                reopened = OrderLedger(path, session_id="2026-11-02")
                try:
                    self.assertEqual(reopened.get(KEY), before)
                    self.assertEqual(reopened.mark_acked(KEY, "paper-1", now=NOW), before)
                finally:
                    reopened.close()

    def test_unsent_or_unacknowledged_terminal_cannot_acquire_ack(self):
        for target in ("CREATED", "CANCELLED", "REJECTED"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as root:
                ledger = OrderLedger(Path(root) / "orders.sqlite", session_id="2026-11-02")
                try:
                    ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                                  limit_price=D("50"), stop_price=D("48"), now=NOW)
                    if target == "CANCELLED":
                        ledger.request_cancel(KEY, now=NOW, require_created=True)
                    if target == "REJECTED":
                        ledger.mark_rejected(KEY, "LOCAL", now=NOW, require_created=True)
                    before = ledger.get(KEY)
                    with self.assertRaisesRegex(ValueError, "^INVALID_TRANSITION$"):
                        ledger.mark_acked(KEY, "paper-1", now=NOW)
                    self.assertEqual(ledger.get(KEY), before)
                finally:
                    ledger.close()

    def test_row_broker_identity_without_matching_ack_receipt_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "orders.sqlite"
            ledger = OrderLedger(path, session_id="2026-11-02")
            try:
                ledger.create(KEY, symbol="SPY", side="BUY", qty=100,
                              limit_price=D("50"), stop_price=D("48"), now=NOW)
                ledger.mark_sent(KEY, now=NOW)
                ledger.mark_acked(KEY, "paper-1", now=NOW)
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE orders SET broker_order_id='paper-2' WHERE client_order_id=?", (KEY,))
                with self.assertRaisesRegex(LedgerIntegrityError, "^ACK_RECEIPT_DIVERGENCE$"):
                    ledger.mark_acked(KEY, "paper-2", now=NOW)
            finally:
                ledger.close()
