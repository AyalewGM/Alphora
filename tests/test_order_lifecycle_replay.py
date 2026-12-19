"""A materialized lifecycle must agree with its local canonical journal."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora.orders import OrderLedger, LedgerIntegrityError

SESSION = "2026-11-02"
OID = "a" * 64
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)


def at(n):
    return T0 + timedelta(seconds=n)


def dump(path):
    with sqlite3.connect(path) as db:
        return tuple(db.iterdump())


class LifecycleReplayTests(unittest.TestCase):
    def seed(self, ledger, side):
        ledger.create(OID, symbol="SPY", side=side, qty=10,
                      limit_price=D("50"), now=at(0))
        ledger.mark_sent(OID, now=at(1))
        ledger.mark_acked(OID, "paper-1", now=at(2))

    def test_materialized_lifecycle_corruption(self):
        cases = (
            ("ACKED", "broker_order_id='paper-other'"),
            ("ACKED", "status='CREATED',broker_order_id=NULL"),
            ("ACKED", "status='CANCELLED'"),
            ("ACKED", "updated_at='" + at(5).isoformat() + "'"),
            ("REJECTED", "terminal_reason='different reason'"),
            ("PARTIAL", "status='CANCEL_PENDING'"),
        )
        for side in ("BUY", "SELL"):
            for state, update in cases:
                with self.subTest(side=side, state=state, update=update), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "ledger.db"
                    ledger = OrderLedger(path, session_id=SESSION)
                    try:
                        self.seed(ledger, side)
                        if state == "REJECTED":
                            ledger.mark_rejected(OID, "original reason", now=at(3))
                        elif state == "PARTIAL":
                            ledger.record_fill(OID, "f1", 4, D("50"),
                                               occurred_at=at(2), now=at(3))
                        with sqlite3.connect(path) as db:
                            db.execute("UPDATE orders SET " + update + " WHERE client_order_id=?", (OID,))
                        before = dump(path)
                        expected_error = ("ACK_RECEIPT_DIVERGENCE"
                                          if "broker_order_id" in update
                                          else "LEDGER_STATE_CORRUPT")
                        for action in (
                            lambda: ledger.get(OID),
                            ledger.orders, ledger.open_orders, ledger.pending_reconcile,
                            lambda: ledger.fills(OID),
                            lambda: ledger.mark_sent(OID, now=at(6), require_dispatch_slot=True),
                            lambda: ledger.mark_acked(OID, "paper-1", now=at(6)),
                            lambda: ledger.record_fill(OID, "next", 1, D("50"),
                                                       occurred_at=at(5), now=at(6)),
                        ):
                            with self.assertRaisesRegex(LedgerIntegrityError, "^" + expected_error + "$"):
                                action()
                            self.assertEqual(dump(path), before)
                    finally:
                        ledger.close()
                    with self.assertRaisesRegex(LedgerIntegrityError, "^" + expected_error + "$"):
                        OrderLedger(path, session_id=SESSION).close()
                    self.assertEqual(dump(path), before)

    def test_semantically_illegal_but_hash_valid_events(self):
        for kind, detail in (("ACKED", {"broker_order_id": "paper-1"}),
                             ("SENT", {}), ("EXPIRED", {})):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.db"
                ledger = OrderLedger(path, session_id=SESSION)
                try:
                    self.seed(ledger, "BUY")
                    with ledger._write():
                        ledger._append_event(OID, kind, detail, at(3))
                    before = dump(path)
                    with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
                        ledger.get(OID)
                    self.assertEqual(dump(path), before)
                finally:
                    ledger.close()

    def test_valid_partial_cancel_and_late_ack_replay(self):
        for side in ("BUY", "SELL"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.db"
                ledger = OrderLedger(path, session_id=SESSION)
                try:
                    self.seed(ledger, side)
                    ledger.record_fill(OID, "f1", 4, D("50"), fee=D(".25"),
                                       occurred_at=at(1), now=at(3))
                    ledger.request_cancel(OID, now=at(4))
                    pending = ledger.record_fill(OID, "f2", 2, D("50"),
                                                 occurred_at=at(2), now=at(5))
                    self.assertEqual((pending.status, pending.filled), ("CANCEL_PENDING", 6))
                    final = ledger.mark_cancelled(OID, now=at(6))
                finally:
                    ledger.close()
                ledger = OrderLedger(path, session_id=SESSION)
                try:
                    before = dump(path)
                    self.assertEqual(ledger.mark_acked(OID, "paper-1", now=at(8)), final)
                    self.assertEqual(ledger.record_fill(OID, "f1", 4, D("50"),
                                                        fee=D(".25"), occurred_at=at(1),
                                                        now=at(8)), final)
                    self.assertEqual(dump(path), before)
                finally:
                    ledger.close()
