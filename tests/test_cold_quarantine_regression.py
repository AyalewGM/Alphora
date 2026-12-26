"""P0 failing-before evidence, not an operational owner or release gate.

The existing #291 cold diagnostic retains the unexpected trigger. Verify
that a failed publication still forbids new exposure after that transient
schema evidence has disappeared. Only a mocked local adapter boundary is
used. Both initial journal modes are explicitly observed to reopen in WAL.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations

SESSION = "2026-11-02"

PUBLISH = """
import os, sys
from alphora.reservations import OfflineReservations
path, session = sys.argv[1:]
book = OfflineReservations(path, session_id=session, storage_mode="reopen")
assert book._db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
book._db.execute(
    "CREATE TRIGGER guard_side_effect AFTER UPDATE ON reconciliation_guard "
    "WHEN NEW.state='CHECKING' BEGIN "
    "UPDATE book_meta SET value=value WHERE key='cash'; END")
try:
    book.begin_reconciliation()
except ValueError as exc:
    assert str(exc) == "GUARD_POSTCONDITION_FAILED", repr(exc)
else:
    raise AssertionError("publication unexpectedly succeeded")
os._exit(73)
"""

ADMIT = """
import sys
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import patch
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

bp, lp, session = sys.argv[1:]
book = OfflineReservations(bp, session_id=session, storage_mode="reopen")
ledger = OrderLedger(lp, session_id=session)
try:
    assert book._db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    venue = PaperBrokerAdapter()
    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
    at = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
    key = "b" * 64
    plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                     BuyProposal("SPY", D("20"), D("50"), D("48")), key)
    account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
    with patch.object(venue, "dispatch", side_effect=RuntimeError("TEST_BOUNDARY")) as dispatch:
        try:
            cert = reconcile(book, ledger, venue, at=at)
            manager.execute_entry(plan, account, recon=cert, now=at, reconciled=True)
        except (ValueError, RuntimeError) as exc:
            assert dispatch.call_count == 0, (
                "QUARANTINE_MISSING: mock dispatch reached after failed publication", repr(exc))
            assert str(exc) in (
                "RECONCILIATION_GUARDED", "PAPER_BOOK_HALTED",
                "STALE_OR_UNCLEAN_RECONCILIATION", "LEGACY_DISPATCH_SCHEMA_UNVERIFIED",
            ), repr(exc)
        else:
            raise AssertionError("new entry did not fail closed")
        assert dispatch.call_count == 0
    assert ledger.get(key) is None
    assert book.snapshot().reserved_cash == D(0)
    assert book.snapshot().cash == D("100000")
    assert venue.open_orders() == () and venue.positions() == ()
finally:
    book.close()
    ledger.close()
"""

class ColdQuarantineRegressionTests(unittest.TestCase):
    def test_failed_publication_survives_removal_of_trigger_evidence(self):
        for initial_mode in ("DELETE", "WAL"):
            with self.subTest(initial_mode=initial_mode), tempfile.TemporaryDirectory() as tmp:
                bp, lp = Path(tmp) / "book.sqlite", Path(tmp) / "ledger.sqlite"
                OfflineReservations(bp, session_id=SESSION).close()
                OrderLedger(lp, session_id=SESSION).close()
                with closing(sqlite3.connect(bp)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + initial_mode).fetchone(),
                                     (initial_mode.lower(),))
                publication = subprocess.run(
                    [sys.executable, "-c", PUBLISH, str(bp), SESSION],
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(publication.returncode, 73,
                                 publication.stdout + publication.stderr)
                with closing(sqlite3.connect(bp)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                    self.assertEqual(db.execute(
                        "SELECT value FROM book_meta WHERE key='cash'").fetchone(), ("100000",))
                    db.execute("DROP TRIGGER guard_side_effect")
                    db.commit()
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                admission = subprocess.run(
                    [sys.executable, "-c", ADMIT, str(bp), str(lp), SESSION],
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(admission.returncode, 0, admission.stdout + admission.stderr)

    def test_failed_publication_leaves_no_durable_buy_obligations(self):
        """Read both stores independently even when the child dispatch assertion fails."""
        for initial_mode in ("DELETE", "WAL"):
            with self.subTest(initial_mode=initial_mode), tempfile.TemporaryDirectory() as tmp:
                bp, lp = Path(tmp) / "book.sqlite", Path(tmp) / "ledger.sqlite"
                OfflineReservations(bp, session_id=SESSION).close()
                OrderLedger(lp, session_id=SESSION).close()
                with closing(sqlite3.connect(bp)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + initial_mode).fetchone(),
                                     (initial_mode.lower(),))
                publication = subprocess.run(
                    [sys.executable, "-c", PUBLISH, str(bp), SESSION],
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(publication.returncode, 73,
                                 publication.stdout + publication.stderr)
                with closing(sqlite3.connect(bp)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                    db.execute("DROP TRIGGER guard_side_effect")
                    db.commit()

                def readback():
                    # No application constructors or repair writes on readback.
                    with closing(sqlite3.connect(bp.as_uri() + "?mode=ro", uri=True)) as book:
                        cash = book.execute(
                            "SELECT value FROM book_meta WHERE key='cash'").fetchone()
                        holds = tuple(book.execute("SELECT * FROM buy_intents ORDER BY id"))
                    with closing(sqlite3.connect(lp.as_uri() + "?mode=ro", uri=True)) as ledger:
                        orders = tuple(ledger.execute(
                            "SELECT * FROM orders ORDER BY client_order_id"))
                    return cash, holds, orders

                before = readback()
                self.assertEqual(before, (("100000",), (), ()))
                admission = subprocess.run(
                    [sys.executable, "-c", ADMIT, str(bp), str(lp), SESSION],
                    capture_output=True, text=True, timeout=60, check=False)
                # Inspect persisted financial effects before checking child exit.
                # The original dispatch regression remains independently unchanged.
                after = readback()
                self.assertEqual(after, before,
                                 "DURABLE_BUY_OBLIGATION_AFTER_FAILED_PUBLICATION; "
                                 + admission.stdout + admission.stderr)
                self.assertEqual(admission.returncode, 0,
                                 admission.stdout + admission.stderr)
