"""Offline receipt binding regression: materialized fills versus durable journal."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora.orders import OrderLedger, LedgerIntegrityError

SESSION = "2026-11-02"
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
OID = "a" * 64


def at(seconds):
    return T0 + timedelta(seconds=seconds)


def dump(path):
    with sqlite3.connect(path) as db:
        return tuple(db.iterdump())


class FillEventBindingTests(unittest.TestCase):
    def seed(self, path, side):
        ledger = OrderLedger(path, session_id=SESSION)
        self.addCleanup(ledger.close)
        ledger.create(OID, symbol="SPY", side=side, qty=10,
                      limit_price=D("50"), now=at(0))
        ledger.mark_sent(OID, now=at(1))
        ledger.mark_acked(OID, "paper-1", now=at(2))
        price = D("49") if side == "BUY" else D("51")
        ledger.record_fill(OID, "first", 4, price, fee=D("0.25"),
                           occurred_at=at(1), now=at(3))
        ledger.request_cancel(OID, now=at(4))
        return ledger, price

    def test_materialized_fill_corruption_rejects_read_replay_and_new_fill(self):
        for side in ("BUY", "SELL"):
            for field in ("price", "fee", "occurred_at", "fill_id"):
                with self.subTest(side=side, field=field), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "orders.sqlite"
                    ledger, price = self.seed(path, side)
                    altered = {"price": "48" if side == "BUY" else "52",
                               "fee": "9", "occurred_at": at(2).isoformat(),
                               "fill_id": "renamed"}[field]
                    with sqlite3.connect(path) as db:
                        db.execute("UPDATE order_fills SET " + field +
                                   "=? WHERE fill_id='first'", (altered,))
                    before = dump(path)
                    actions = (
                        lambda: ledger.fills(OID),
                        lambda: ledger.record_fill(
                            OID, altered if field == "fill_id" else "first", 4,
                            D(altered) if field == "price" else price,
                            fee=D(altered) if field == "fee" else D("0.25"),
                            occurred_at=at(2) if field == "occurred_at" else at(1),
                            now=at(5)),
                        lambda: ledger.record_fill(
                            OID, "next", 6, price, fee=D("0.50"),
                            occurred_at=at(5), now=at(5)),
                    )
                    for action in actions:
                        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                            action()
                        self.assertEqual(dump(path), before)
                    ledger.close()
                    with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                        reopened = OrderLedger(path, session_id=SESSION)
                        reopened.close()
                    self.assertEqual(dump(path), before)

    def test_valid_delayed_occurrence_and_exact_replay_survive_reopen(self):
        for side in ("BUY", "SELL"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "orders.sqlite"
                ledger, price = self.seed(path, side)
                final = ledger.record_fill(
                    OID, "next", 6, price, fee=D("0.50"),
                    occurred_at=at(2), now=at(5))
                self.assertEqual((final.status, final.filled), ("FILLED", 10))
                ledger.close()
                reopened = OrderLedger(path, session_id=SESSION)
                try:
                    before = dump(path)
                    self.assertEqual(reopened.record_fill(
                        OID, "first", 4, price, fee=D("0.25"),
                        occurred_at=at(1), now=at(6)), final)
                    self.assertEqual(reopened.record_fill(
                        OID, "next", 6, price, fee=D("0.50"),
                        occurred_at=at(2), now=at(6)), final)
                    self.assertEqual(dump(path), before)
                    self.assertEqual(len(reopened.fills(OID)), 2)
                finally:
                    reopened.close()
