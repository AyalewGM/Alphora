"""Cold local conflict diagnostics: no network, no real orders.

A passing failure case records missing FATAL publication, not a repaired guard.
The durable SENT slot must still prevent cached-CLEAN admission on restart.
WAL-only runtime coverage: both active stores must report WAL.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan, ExitPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
BUY = "a" * 64
SELL = "b" * 64

CHILD = """
import os, sqlite3, sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import patch
from alphora.broker.base import DispatchRequest
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

bp, lp, side, fault = sys.argv[1:]
t0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
def at(s=0): return t0 + timedelta(seconds=s)
session = "2026-11-02"
buy, sell = "a"*64, "b"*64
book = OfflineReservations(bp, session_id=session, storage_mode="reopen")
ledger = OrderLedger(lp, session_id=session)
assert book._db.execute('PRAGMA main.journal_mode').fetchone() == ('wal',)
assert ledger._db.execute('PRAGMA main.journal_mode').fetchone() == ('wal',)
venue = PaperBrokerAdapter()
mgr = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
proposal = BuyProposal("SPY", D("100"), D("50"), D("48"))
if side == "SELL":
    plan = EntryPlan(True, "PAPER_BUY_ALLOWED", proposal, buy)
    mgr.execute_entry(plan, account, recon=reconcile(book, ledger, venue, at=at()),
                      now=at(), reconciled=True)
    mgr.advance({"SPY": D("49")}, at=at(1))
    key, qty, limit, stop = sell, 40, D("48"), None
else:
    book.reserve_buy(buy, account, proposal, reconciled=True)
    key, qty, limit, stop = buy, 100, D("50"), D("48")
created = ledger.create(key, symbol="SPY", side=side, qty=qty,
                        limit_price=limit, stop_price=stop, now=at(2))
prior = venue.dispatch(DispatchRequest("SPY", side, qty-1, limit),
                       client_order_id=key)
assert prior.accepted
finish = book.finish_reconciliation
def fail_fatal(token, *, fatal):
    assert fatal
    # Install only after dispatch fence exits; actual SQLite UPDATE fails.
    book._db.execute("CREATE TEMP TRIGGER injected_fatal_failure "
                     "BEFORE UPDATE ON main.reconciliation_guard "
                     "WHEN NEW.state='FATAL' BEGIN "
                     "SELECT RAISE(ABORT, 'INJECTED_FATAL_FAILURE'); END")
    return finish(token, fatal=fatal)
before = book.snapshot()
assert book._db.execute('PRAGMA main.journal_mode').fetchone() == ('wal',)
assert ledger._db.execute('PRAGMA main.journal_mode').fetchone() == ('wal',)
try:
    if fault == "yes":
        with patch.object(book, "finish_reconciliation", side_effect=fail_fatal):
            mgr._send(created, now=at(3))
    else:
        mgr._send(created, now=at(3))
except sqlite3.IntegrityError as exc:
    assert fault == "yes" and "INJECTED_FATAL_FAILURE" in str(exc), repr(exc)
except RuntimeError as exc:
    assert fault == "no" and str(exc) == "DISPATCH_CLIENT_ORDER_ID_CONFLICT", repr(exc)
else:
    raise AssertionError("expected conflict or failed guard publication")
assert ledger.get(key).status == "SENT"
assert book.snapshot() == replace(before, halted=(fault == "no"))
assert book.reconciliation_guarded() == (fault == "no")
os._exit(73)
"""

class ColdConflictDiagnostics(unittest.TestCase):
    def test_cold_conflict_outcome_and_cached_clean_denial(self):
        for side in ("BUY", "SELL"):
            for fault in ("yes", "no"):
                with self.subTest(journal="WAL", side=side, fault=fault), tempfile.TemporaryDirectory() as tmp:
                    bp, lp = Path(tmp)/"book.sqlite", Path(tmp)/"orders.sqlite"
                    with closing(OfflineReservations(bp, session_id=SESSION)) as book, closing(OrderLedger(lp, session_id=SESSION)) as ledger:
                        self.assertEqual(book._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                        self.assertEqual(ledger._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                        cached = reconcile(book, ledger, PaperBrokerAdapter(), at=T0)
                        self.assertEqual(cached.status, "CLEAN")
                    child = subprocess.run([sys.executable, "-c", CHILD, str(bp), str(lp), side, fault],
                                           capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(child.returncode, 73, child.stdout+child.stderr)
                    with closing(sqlite3.connect(bp)) as db:
                        self.assertEqual(db.execute("SELECT state FROM reconciliation_guard WHERE id=1").fetchone(),
                                         ("CLEAR" if fault == "yes" else "FATAL",))
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    with closing(OfflineReservations(bp, session_id=SESSION, storage_mode="reopen")) as book, closing(OrderLedger(lp, session_id=SESSION)) as ledger:
                        self.assertEqual(book._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                        self.assertEqual(ledger._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                        # Fresh process's in-memory venue is gone. Empty lookup
                        # cannot establish negative outcome for either side.
                        venue = PaperBrokerAdapter()
                        mgr = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                        key = BUY if side == "BUY" else SELL
                        self.assertIsNone(venue.order_by_client(key))
                        before = book.snapshot(), ledger.orders()
                        self.assertEqual(ledger.get(key).status, "SENT")
                        self.assertEqual(before[0].halted, fault == "no")
                        self.assertEqual(before[0].cash, D("100000" if side == "BUY" else "95100"))
                        self.assertEqual(before[0].reserved_cash, D("5000" if side == "BUY" else "0"))
                        self.assertEqual(before[0].positions, () if side == "BUY" else (("SPY",100,D("4900")),))
                        now = T0 + timedelta(seconds=4)
                        for _ in range(2):
                            self.assertIn("UNRESOLVED_DISPATCH:"+key, mgr.sync(now=now))
                        with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                            mgr.cancel(key, now=now)
                        account = PaperAccount(D("100000"), D("100000"), book.snapshot().cash, D(0), SESSION)
                        entry = EntryPlan(True, "PAPER_BUY_ALLOWED", BuyProposal("QQQ", D("10"), D("50"), D("48")), "c"*64)
                        exit_plan = ExitPlan("PROPOSE_PAPER_SELL", "PROTECTIVE_EXIT", D("1"), "d"*64, "SPY")
                        # Separate manager/connections, with a genuinely
                        # earlier CLEAN snapshot; deterministic stale follow-up,
                        # not a simultaneous dispatch race.
                        with closing(OfflineReservations(bp, session_id=SESSION, storage_mode="reopen")) as other_book, closing(OrderLedger(lp, session_id=SESSION)) as other_ledger:
                            self.assertEqual(other_book._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                            self.assertEqual(other_ledger._db.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
                            other = PaperOrderManager(book=other_book, ledger=other_ledger, adapter=venue)
                            with patch.object(venue, "dispatch") as dispatch:
                                with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                                    other.execute_entry(entry, account, recon=cached, now=now, reconciled=True)
                                with self.assertRaisesRegex(ValueError, "UNRESOLVED_DISPATCH"):
                                    other.execute_exit(exit_plan, symbol="SPY", limit_price=D("48"), recon=cached, now=now)
                                dispatch.assert_not_called()
                        self.assertEqual((book.snapshot(), ledger.orders()), before)
                        self.assertEqual(ledger.fills(key), ())
                        self.assertEqual(venue.open_orders(), ())
