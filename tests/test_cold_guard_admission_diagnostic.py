"""Cold legacy manager containment after failed guard publication.

Disposable local stores only, with a mocked dispatch boundary. This checks
persistent unexpected-trigger refusal and local FATAL fallback, not
durable independent quarantine, full runtime admission or permission to
dispatch.
"""
from contextlib import closing
from dataclasses import replace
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
path, session, case = sys.argv[1:]
book = OfflineReservations(path, session_id=session, storage_mode="reopen")
if case == "failed":
    book._db.execute(
        "CREATE TRIGGER guard_side_effect AFTER UPDATE ON reconciliation_guard "
        "WHEN NEW.state='CHECKING' BEGIN "
        "UPDATE book_meta SET value=value WHERE key='cash'; END")
    try:
        book.begin_reconciliation()
    except ValueError as exc:
        if str(exc) != "GUARD_POSTCONDITION_FAILED":
            raise
    else:
        os._exit(70)
elif case != "clear":
    token = book.begin_reconciliation()
    if token is None:
        os._exit(71)
    if case == "fatal" and not book.finish_reconciliation(token, fatal=True):
        os._exit(72)
# Abrupt death after publication attempt: no application cleanup.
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
from alphora.reconcile import Reconciliation, reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

bp, lp, session, case = sys.argv[1:]
book = OfflineReservations(bp, session_id=session, storage_mode="reopen")
ledger = OrderLedger(lp, session_id=session)
try:
    venue = PaperBrokerAdapter()
    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
    at = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
    if case == "clear":
        cert = reconcile(book, ledger, venue, at=at)
        if cert.status != "CLEAN":
            raise AssertionError(cert)
    else:
        # Direct inspection must now refuse BEFORE reading venue truth.
        # Still independently test manager refusal with a caller-forged
        # CLEAN certificate, so the existing admission test is not bypassed.
        expected_read = "RECONCILIATION_GUARDED"
        with patch.object(venue, "account_snapshot") as read:
            try:
                reconcile(book, ledger, venue, at=at)
            except ValueError as exc:
                assert str(exc) == expected_read, repr(exc)
                assert read.call_count == 0
            else:
                raise AssertionError("unguarded direct observation")
        cert = Reconciliation("CLEAN", session, at, (), D("100000"),
                              D("100000"), 0)
    key = "a" * 64
    plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                     BuyProposal("SPY", D("20"), D("50"), D("48")), key)
    account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), session)
    with patch.object(venue, "dispatch", side_effect=RuntimeError("TEST_BOUNDARY")) as dispatch:
        try:
            manager.execute_entry(plan, account, recon=cert, now=at, reconciled=True)
        except (RuntimeError, ValueError) as exc:
            if case == "clear":
                # Healthy legacy control reaches ONLY the mocked boundary.
                assert str(exc) == "TEST_BOUNDARY", repr(exc)
                assert dispatch.call_count == 1
                assert ledger.get(key).status == "SENT"
                assert book.snapshot().reserved_cash == D("1000")
            else:
                expected = ("LEGACY_DISPATCH_SCHEMA_UNVERIFIED"
                            if case == "failed" else "PAPER_BOOK_HALTED")
                assert str(exc) == expected, repr(exc)
                assert dispatch.call_count == 0
                assert ledger.get(key) is None
                assert book.snapshot().reserved_cash == D(0)
        else:
            raise AssertionError("expected admission refusal or test boundary")
    assert venue.open_orders() == ()
    assert venue.positions() == ()
    assert book.snapshot().cash == D("100000")
finally:
    book.close()
    ledger.close()
"""

class ColdGuardAdmissionDiagnosticTests(unittest.TestCase):
    def test_failed_publication_vs_durable_checking_and_fatal(self):
        for journal in ("DELETE", "WAL"):
            for case, expected in (("failed", "FATAL"), ("checking", "CHECKING"),
                                   ("fatal", "FATAL"), ("clear", "CLEAR")):
                with self.subTest(journal=journal, case=case), tempfile.TemporaryDirectory() as tmp:
                    bp, lp = Path(tmp) / "book.sqlite", Path(tmp) / "ledger.sqlite"
                    book = OfflineReservations(bp, session_id=SESSION)
                    book.close()
                    ledger = OrderLedger(lp, session_id=SESSION)
                    ledger.close()
                    with closing(sqlite3.connect(bp)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                                         journal.lower())
                    publication = subprocess.run(
                        [sys.executable, "-c", PUBLISH, str(bp), SESSION, case],
                        capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(publication.returncode, 73,
                                     publication.stdout + publication.stderr)
                    with closing(sqlite3.connect(bp)) as db:
                        self.assertEqual(db.execute(
                            "SELECT state FROM reconciliation_guard WHERE id=1").fetchone(),
                            (expected,))
                        self.assertEqual(db.execute(
                            "SELECT value FROM book_meta WHERE key='cash'").fetchone(),
                            ("100000",))
                    admission = subprocess.run(
                        [sys.executable, "-c", ADMIT, str(bp), str(lp), SESSION, case],
                        capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(admission.returncode, 0, admission.stdout + admission.stderr)


    def test_writer_fence_rechecks_trigger_after_early_admission(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.sqlite"
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    self.assertEqual(book._db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                                     journal.lower())
                    book._require_legacy_dispatch_namespace()
                    before = book.snapshot()
                    self.assertFalse(before.halted)
                    self.assertEqual(book._guard_state(), ("CLEAR", None))
                    with closing(sqlite3.connect(path)) as other:
                        other.execute(
                            "CREATE TRIGGER unexpected AFTER UPDATE ON book_meta BEGIN SELECT 1; END")
                        other.commit()
                    with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                        with book.local_dispatch_fence():
                            self.fail("unexpected schema entered dispatch fence")
                    self.assertFalse(book._db.in_transaction)
                    self.assertEqual(book._guard_state(), ("FATAL", None))
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                    # Observe the committed refusal from a separate connection,
                    # then remove only the offending trigger and reopen cold.
                    with closing(sqlite3.connect(path)) as other:
                        self.assertEqual(other.execute(
                            "SELECT state, token FROM reconciliation_guard WHERE id=1"
                        ).fetchone(), ("FATAL", None))
                        other.execute("DROP TRIGGER unexpected")
                        other.commit()
                finally:
                    book.close()
                cold = OfflineReservations(path, session_id=SESSION, storage_mode="reopen")
                try:
                    self.assertEqual(cold._guard_state(), ("FATAL", None))
                    self.assertEqual(cold.snapshot(), replace(before, halted=True))
                    for fence in (cold.local_dispatch_fence,
                                  cold.local_new_sell_intent_fence):
                        with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                            with fence():
                                self.fail("cold quarantine allowed admission")
                        self.assertFalse(cold._db.in_transaction)
                    self.assertEqual(cold.snapshot(), replace(before, halted=True))
                finally:
                    cold.close()

    def test_legacy_dispatch_refuses_temp_and_attached_namespace(self):
        for sql in ("CREATE TEMP TABLE shadow(value TEXT)",
                    "ATTACH DATABASE ':memory:' AS other"):
            with self.subTest(sql=sql), tempfile.TemporaryDirectory() as tmp:
                book = OfflineReservations(Path(tmp) / "book.sqlite", session_id=SESSION)
                try:
                    book._require_legacy_dispatch_namespace()
                    book._db.execute(sql)
                    with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                        with book.local_dispatch_fence():
                            self.fail("unexpected namespace entered dispatch fence")
                    self.assertFalse(book._db.in_transaction)
                finally:
                    book.close()
