"""Local immutable order identity must agree with the CREATED journal event."""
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


class CreatedOrderBindingTests(unittest.TestCase):
    def seed(self, ledger, side="BUY", partial=True):
        ledger.create(OID, symbol="SPY", side=side, qty=10,
                      limit_price=D("50.00"), stop_price=D("48.00"),
                      now=at(0))
        if partial:
            ledger.mark_sent(OID, now=at(1))
            ledger.mark_acked(OID, "paper-1", now=at(2))
            ledger.record_fill(OID, "first", 4, D("50"), fee=D("0.25"),
                               occurred_at=at(1), now=at(3))

    def assert_corruption(self, path, ledger, side):
        before = dump(path)
        actions = (
            lambda: ledger.get(OID),
            lambda: ledger.fills(OID),
            lambda: ledger.create(OID, symbol="SPY", side=side, qty=10,
                                  limit_price=D("50.00"), stop_price=D("48.00"),
                                  now=at(0)),
            lambda: ledger.record_fill(OID, "first", 4, D("50"), fee=D("0.25"),
                                       occurred_at=at(1), now=at(4)),
            lambda: ledger.record_fill(OID, "next", 6, D("50"), fee=D("0.50"),
                                       occurred_at=at(4), now=at(4)),
        )
        for action in actions:
            with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                action()
            self.assertEqual(dump(path), before)

    def assert_reopen_rejects(self, path):
        before = dump(path)
        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
            reopened = OrderLedger(path, session_id=SESSION)
            reopened.close()
        self.assertEqual(dump(path), before)

    def test_immutable_order_fields_reject_read_replay_and_post(self):
        for side in ("BUY", "SELL"):
            alterations = {
                "symbol": "QQQ", "side": "SELL" if side == "BUY" else "BUY",
                "qty": 11, "limit_price": "51" if side == "BUY" else "49",
                "stop_price": "47", "time_in_force": "GTC",
                "created_at": at(-1).isoformat(),
            }
            for field, value in alterations.items():
                with self.subTest(side=side, field=field), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "ledger.db"
                    ledger = OrderLedger(path, session_id=SESSION)
                    try:
                        self.seed(ledger, side)
                        with sqlite3.connect(path) as db:
                            db.execute("UPDATE orders SET " + field +
                                       "=? WHERE client_order_id=?", (value, OID))
                        self.assert_corruption(path, ledger, side)
                    finally:
                        ledger.close()
                    self.assert_reopen_rejects(path)

    def test_missing_and_duplicate_created_events_rejected(self):
        for mutation in ("missing", "duplicate"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.db"
                ledger = OrderLedger(path, session_id=SESSION)
                try:
                    self.seed(ledger, partial=False)
                    with ledger._write():
                        if mutation == "missing":
                            ledger._db.execute("DELETE FROM order_events")
                            ledger._db.execute("DELETE FROM sqlite_sequence WHERE name='order_events'")
                        else:
                            ledger._append_event(OID, "CREATED", {
                                "symbol": "SPY", "side": "BUY", "qty": 10,
                                "limit_price": "50.00", "stop_price": "48.00",
                                "time_in_force": "DAY"}, at(1))
                    self.assert_corruption(path, ledger, "BUY")
                finally:
                    ledger.close()
                self.assert_reopen_rejects(path)

    def test_valid_order_exact_replay_and_reopen(self):
        for side in ("BUY", "SELL"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.db"
                ledger = OrderLedger(path, session_id=SESSION)
                try:
                    self.seed(ledger, side)
                    final = ledger.record_fill(OID, "next", 6, D("50"), fee=D("0.50"),
                                               occurred_at=at(2), now=at(4))
                    self.assertEqual((final.status, final.filled), ("FILLED", 10))
                finally:
                    ledger.close()
                reopened = OrderLedger(path, session_id=SESSION)
                try:
                    before = dump(path)
                    self.assertEqual(reopened.create(
                        OID, symbol="SPY", side=side, qty=10, limit_price=D("50"),
                        stop_price=D("48"), now=at(5)), final)
                    self.assertEqual(reopened.record_fill(
                        OID, "first", 4, D("50"), fee=D("0.25"),
                        occurred_at=at(1), now=at(5)), final)
                    self.assertEqual(dump(path), before)
                finally:
                    reopened.close()
