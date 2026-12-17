"""Process-death characterization of initial halt publication, no prior guard.

The pre-arm in this test is an explicit fixture, NOT a runtime admission
integration. The unarmed control documents the current safety gap. Passing
this test must not be interpreted as authorization for new exposure.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora._independent_veto_prepare import _DDL, _observe_veto, _prepare_veto
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount, INITIAL_EQUITY

SESSION = "2026-11-09"
PORTFOLIO = "halt-fixture"
TOKEN = "initial-halt"

CHILD = """
import os, sys
from datetime import datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo
from alphora._independent_veto_prepare import _prepare_veto
from alphora.offline_portfolio_mark import SourceQuote
from alphora.offline_portfolio_observer import observe_offline_portfolio_mark
from alphora.reservations import OfflineReservations
from alphora.risk import PaperAccount, INITIAL_EQUITY
bp, vp, method, arm = sys.argv[1:]
book = OfflineReservations(bp, session_id="2026-11-09", storage_mode="reopen")
assert book._guard_state() == ("CLEAR", None)
assert book._meta("halted") == "0"
if arm == "armed":
    _prepare_veto(vp, portfolio="halt-fixture", token="initial-halt")
book._db.execute(
    "CREATE TEMP TRIGGER extra_halt_write AFTER UPDATE OF value ON main.book_meta "
    "WHEN NEW.key='halted' AND NEW.value='1' BEGIN "
    "UPDATE book_meta SET value='90001' WHERE key='cash'; END")
try:
    if method == "manual":
        book.halt()
    elif method == "account":
        book.observe_daily_loss(PaperAccount(
            D("98000"), INITIAL_EQUITY, D("90000"), D("-2000"), "2026-11-09"),
            reconciled=True)
    else:
        now = datetime(2026, 11, 9, 10, tzinfo=ZoneInfo("America/New_York"))
        observe_offline_portfolio_mark(
            book, (SourceQuote("SPY", D("80"), D("80.10"), now, True),),
            as_of=now, reconciled=True, session_verified=True)
except ValueError as exc:
    if str(exc) != "HALT_POSTCONDITION_FAILED":
        raise
else:
    os._exit(70)
# TEMP trigger vanishes on process death. No retry or cleanup.
os._exit(73)
"""


class ColdInitialHaltVetoTests(unittest.TestCase):
    def test_initial_halt_failure_with_and_without_prearmed_evidence(self):
        for journal in ("DELETE", "WAL"):
            for method in ("manual", "account", "quote"):
                for arm in ("unarmed", "armed"):
                    with self.subTest(journal=journal, method=method, arm=arm), tempfile.TemporaryDirectory() as tmp:
                        bp, vp = Path(tmp) / "book.sqlite", Path(tmp) / "veto.sqlite"
                        with closing(OfflineReservations(bp, session_id=SESSION)) as book:
                            account = PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                                                   INITIAL_EQUITY, D(0), SESSION)
                            book.reserve_buy("buy", account, BuyProposal(
                                "SPY", D("100"), D("100"), D("99")), reconciled=True)
                            book.record_hypothetical_fill("buy", "fill", 100, D("100"))
                            before = book.snapshot()
                            self.assertEqual(book._guard_state(), ("CLEAR", None))
                            self.assertEqual(book._meta("halted"), "0")
                        with closing(sqlite3.connect(bp)) as db:
                            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                             (journal.lower(),))
                        with closing(sqlite3.connect(vp)) as db:
                            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                             (journal.lower(),))
                            db.execute(_DDL)
                            db.execute("INSERT INTO veto_prepare_v1 VALUES (1,?,0,'CLEAR',NULL)",
                                       (PORTFOLIO,))
                            db.commit()
                        child = subprocess.run(
                            [sys.executable, "-c", CHILD, str(bp), str(vp), method, arm],
                            capture_output=True, text=True, timeout=60, check=False)
                        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                        with closing(OfflineReservations(bp, session_id=SESSION,
                                                         storage_mode="reopen")) as book:
                            self.assertEqual(book.snapshot(), before)
                            self.assertEqual(book._guard_state(), ("CLEAR", None))
                            self.assertEqual(book._meta("halted"), "0")
                            book._require_legacy_dispatch_namespace()
                        expected = ((1, "PENDING", TOKEN) if arm == "armed"
                                    else (0, "CLEAR", None))
                        self.assertEqual(_observe_veto(vp, portfolio=PORTFOLIO), expected)
                        if arm == "armed":
                            self.assertEqual(_prepare_veto(vp, portfolio=PORTFOLIO,
                                                          token=TOKEN), expected)
                            with self.assertRaises(ValueError):
                                _prepare_veto(vp, portfolio=PORTFOLIO, token="competing-owner")
