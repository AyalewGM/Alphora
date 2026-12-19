"""Actual local ledger COMMIT acknowledgement fault regressions.

No manager, venue, or admission authority; an exception is not proof of no
financial effect. The ledger constructor normally requires WAL; DELETE is
used here only on the injected test connection, not as a runtime policy.
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.orders import OrderLedger


class _CommitFaultConnection(sqlite3.Connection):
    fault = None
    rollback_attempts = 0

    def execute(self, sql, parameters=()):
        if sql == "ROLLBACK":
            self.rollback_attempts += 1
        if sql == "COMMIT" and self.fault is not None:
            fault, self.fault = self.fault, None
            if fault == "after":
                super().execute(sql, parameters)
            raise sqlite3.OperationalError("injected ledger commit acknowledgement failure")
        return super().execute(sql, parameters)


class LedgerCommitAckTests(unittest.TestCase):
    def _case(self, operation, mode, fault):
        session = "2026-11-02"
        now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        ident, other = "a" * 64, "b" * 64
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.sqlite"
            with closing(OrderLedger(path, session_id=session)) as ledger:
                for order in (ident, other):
                    ledger.create(order, symbol="SPY", side="BUY", qty=1,
                                  limit_price=D("50"), stop_price=D("48"), now=now)
                if operation == "fill":
                    ledger.mark_sent(ident, now=now, require_dispatch_slot=True)
                    ledger.mark_acked(ident, "synthetic-ack", now=now)
                before = ledger.get(ident)
                ledger.close()
                ledger._db = sqlite3.connect(path, isolation_level=None,
                                             factory=_CommitFaultConnection)
                db = ledger._db
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(),
                                 (mode.lower(),))
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA foreign_keys=ON")
                before_dump = tuple(db.iterdump())

                def invoke(store):
                    if operation == "sent":
                        return store.mark_sent(ident, now=now, require_dispatch_slot=True)
                    return store.record_fill(ident, "synthetic-fill", 1, D("49"),
                                             fee=D("0.01"), occurred_at=now, now=now)

                db.fault = fault
                with self.assertRaisesRegex(sqlite3.OperationalError,
                                            "injected ledger commit acknowledgement failure"):
                    invoke(ledger)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.rollback_attempts, int(fault == "before"))
            with closing(OrderLedger(path, session_id=session)) as reopened:
                recovered = reopened.get(ident)
                self.assertEqual(reopened.get(other).status, "CREATED")
                if fault == "before":
                    self.assertEqual(recovered, before)
                    self.assertEqual(tuple(reopened._db.iterdump()), before_dump)
                elif operation == "sent":
                    self.assertEqual(recovered.status, "SENT")
                    committed = tuple(reopened._db.iterdump())
                    for order in (ident, other):
                        with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                            reopened.mark_sent(order, now=now, require_dispatch_slot=True)
                    self.assertEqual(tuple(reopened._db.iterdump()), committed)
                else:
                    self.assertEqual(recovered.status, "FILLED")
                    self.assertEqual(recovered.filled, 1)
                    fills = reopened.fills(ident)
                    self.assertEqual(len(fills), 1)
                    self.assertEqual(fills[0].fee, D("0.01"))
                    committed = tuple(reopened._db.iterdump())
                    # Exact receipt replay only after verified durable read.
                    self.assertEqual(invoke(reopened), recovered)
                    self.assertEqual(tuple(reopened._db.iterdump()), committed)
                self.assertEqual(reopened._db.execute("PRAGMA integrity_check").fetchall(),
                                 [("ok",)])

    def test_sent_commit_acknowledgement(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("sent", mode, fault)

    def test_fill_commit_acknowledgement(self):
        for mode in ("DELETE", "WAL"):
            for fault in ("before", "after"):
                with self.subTest(mode=mode, fault=fault):
                    self._case("fill", mode, fault)
