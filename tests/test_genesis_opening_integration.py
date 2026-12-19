"""Application-path genesis baseline consistency; no runtime rollover."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.reconcile import reconcile
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 21, tzinfo=timezone.utc)


class WrongOpeningVenue(PaperBrokerAdapter):
    def account_snapshot(self):
        return replace(super().account_snapshot(),
                       session_open_equity=D("105000"))


class GenesisOpeningIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "book.sqlite"
        self.book = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                                  session_id=SESSION)
        self.addCleanup(self.ledger.close)

    def test_opening_mismatch_fatal_and_restart_veto(self):
        venue = WrongOpeningVenue()
        snap = self.book.snapshot()
        self.assertEqual(snap.session_open_equity, D("100000"))
        self.assertEqual(snap.cash, venue.account_snapshot().cash)
        certificate = reconcile(self.book, self.ledger, venue, at=NOW)
        self.assertEqual(certificate.status, "FATAL")
        self.assertIn("SESSION_OPEN_EQUITY_MISMATCH",
                      {diff.kind for diff in certificate.diffs})
        day = SessionDay(SESSION, NOW,
                         {"SPY": Bar(date(2026, 11, 2), *([D("50")] * 4), 1000)},
                         {"SPY": SessionSignal("WATCHLIST", "VERIFIED")})
        report = PaperSessionRunner(book=self.book, ledger=self.ledger,
                                    adapter=venue).run((day,))
        self.assertTrue(report.halted)
        self.assertEqual(report.days[0].recon_status, "FATAL")
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(venue.open_orders(), ())
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            clean_venue = PaperBrokerAdapter()
            # A later matching venue does not clear the one-way guard.
            retry = PaperSessionRunner(book=reopened, ledger=self.ledger,
                                       adapter=clean_venue).run((day,))
            self.assertTrue(retry.halted)
            self.assertEqual(self.ledger.orders(), ())
        finally:
            reopened.close()

    def test_opening_mismatch_interrupted_fatal_stays_guarded_after_repair(self):
        # A one-cent difference in the loss denominator is not a cash
        # tolerance. The actual runner must persist CHECKING before seeing it.
        class PennyOpeningVenue(PaperBrokerAdapter):
            def account_snapshot(self):
                return replace(super().account_snapshot(),
                               session_open_equity=D("100000.01"))

        venue = PennyOpeningVenue()
        day = SessionDay(SESSION, NOW,
                         {"SPY": Bar(date(2026, 11, 2), *([D("50")] * 4), 1000)},
                         {"SPY": SessionSignal("WATCHLIST", "VERIFIED")})
        before = self.book.snapshot()
        venue_before = venue.account_snapshot()
        self.assertEqual(before.cash, venue_before.cash)
        certificate = reconcile(self.book, self.ledger, venue, at=NOW)
        self.assertEqual(certificate.status, "FATAL")
        self.assertIn("SESSION_OPEN_EQUITY_MISMATCH",
                      {diff.kind for diff in certificate.diffs})

        # Simulate a failed FATAL write after the real mismatch is observed.
        # CHECKING must already be durable; failing to latch FATAL is not
        # permission to admit a new order or silently clear on clean restart.
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER ignore_opening_fatal BEFORE UPDATE
                ON reconciliation_guard WHEN NEW.state='FATAL'
                BEGIN SELECT RAISE(IGNORE); END""")
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_WRITE_MISMATCH"):
            PaperSessionRunner(book=self.book, ledger=self.ledger,
                               adapter=venue).run((day,))
        with sqlite3.connect(self.path) as db:
            guard = db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone()
            self.assertEqual(guard[0], "CHECKING")
            self.assertIsNotNone(guard[1])
            db.execute("DROP TRIGGER ignore_opening_fatal")
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(venue.account_snapshot(), venue_before)
        self.assertEqual(venue.open_orders(), ())

        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            clean = PaperBrokerAdapter()
            self.assertEqual(reconcile(reopened, self.ledger, clean,
                                       at=NOW).status, "CLEAN")
            retry = PaperSessionRunner(book=reopened, ledger=self.ledger,
                                       adapter=clean).run((day,))
            self.assertTrue(retry.halted)
            self.assertEqual(retry.days[0].recon_status, "FATAL")
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            self.assertEqual(self.ledger.orders(), ())
            self.assertEqual(clean.open_orders(), ())
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute(
                    "SELECT state,token FROM reconciliation_guard").fetchone(),
                    guard)
        finally:
            reopened.close()

