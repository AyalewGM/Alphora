"""Application-path genesis baseline consistency; no runtime rollover."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import LedgerIntegrityError, OrderLedger
from alphora.reconcile import reconcile
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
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

    def test_corrupted_persisted_opening_is_not_new_session(self):
        for value in ("105000", "95000", "NaN"):
            with self.subTest(value=value):
                with sqlite3.connect(self.path) as db:
                    db.execute("UPDATE book_meta SET value=? WHERE key='starting_cash'",
                               (value,))
                with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                    self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM book_meta WHERE key='starting_cash'")
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.book.snapshot()

    def test_live_book_rejects_session_or_policy_metadata_changes(self):
        for key, bad in (("session_id", "2026-11-03"),
                         ("risk_policy", "unapproved-policy")):
            with self.subTest(key=key):
                with sqlite3.connect(self.path) as db:
                    original = db.execute("SELECT value FROM book_meta WHERE key=?",
                                          (key,)).fetchone()[0]
                    db.execute("UPDATE book_meta SET value=? WHERE key=?", (bad, key))
                try:
                    with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                        self.book.snapshot()
                    with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                        self.book.begin_reconciliation()
                finally:
                    with sqlite3.connect(self.path) as db:
                        db.execute("UPDATE book_meta SET value=? WHERE key=?",
                                   (original, key))
                self.assertEqual(self.book.snapshot().session_id, SESSION)
                self.assertTrue(self.book.reconciliation_guarded())
                self.assertTrue(self.book.snapshot().halted)

    def test_live_empty_ledger_cannot_adopt_edited_session(self):
        path = Path(self.tmp.name) / "orders.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("UPDATE ledger_meta SET value=? WHERE key='session_id'",
                       ("2026-11-03",))
        with self.assertRaisesRegex(LedgerIntegrityError, "LEDGER_STATE_CORRUPT"):
            self.ledger.orders()
        # The original identity is retained in the open handle; there was
        # no ledger or book mutation through the failed query.
        self.assertEqual(self.ledger.session_id, SESSION)
        self.assertEqual(self.book.snapshot().session_id, SESSION)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_clean_finish_revalidates_metadata_and_persists_fatal(self):
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        with sqlite3.connect(self.path) as db:
            original = db.execute("SELECT value FROM book_meta WHERE key='risk_policy'").fetchone()[0]
            db.execute("UPDATE book_meta SET value='unapproved-policy' WHERE key='risk_policy'")
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.book.finish_reconciliation(token, fatal=False)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state,token FROM reconciliation_guard").fetchone(),
                             ("FATAL", None))
            db.execute("UPDATE book_meta SET value=? WHERE key='risk_policy'", (original,))
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            self.book.finish_reconciliation(token, fatal=False)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertIsNone(reopened.begin_reconciliation())
        finally:
            reopened.close()

    def test_observed_corruption_invalidates_inflight_clean_even_after_repair(self):
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE book_meta SET value='2026-11-03' WHERE key='session_id'")
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE book_meta SET value=? WHERE key='session_id'", (SESSION,))
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            self.book.finish_reconciliation(token, fatal=False)
        self.assertTrue(self.book.snapshot().halted)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
        finally:
            reopened.close()


    def test_daily_loss_observer_persists_corruption_across_handles(self):
        observer = OfflineReservations(self.path, session_id=SESSION)
        try:
            token = self.book.begin_reconciliation()
            self.assertIsNotNone(token)
            with sqlite3.connect(self.path) as db:
                original = db.execute(
                    "SELECT value FROM book_meta WHERE key='risk_policy'").fetchone()[0]
                db.execute("UPDATE book_meta SET value='unapproved' WHERE key='risk_policy'")
            account = PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), SESSION)
            with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                observer.observe_daily_loss(account, reconciled=True)
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute(
                    "SELECT state,token FROM reconciliation_guard").fetchone(), ("FATAL", None))
                db.execute("UPDATE book_meta SET value=? WHERE key='risk_policy'", (original,))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
                self.book.finish_reconciliation(token, fatal=False)
        finally:
            observer.close()
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertIsNone(reopened.begin_reconciliation())
        finally:
            reopened.close()

    def test_accounting_preflight_quarantines_without_partial_mutation(self):
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), SESSION)
        proposal = BuyProposal("SPY", D("2"), D("50"), D("45"))
        for operation in ("fill", "sell", "cancel"):
            with self.subTest(operation=operation):
                path = Path(self.tmp.name) / (operation + ".sqlite")
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    book.reserve_buy("intent", account, proposal, reconciled=True)
                    if operation == "sell":
                        book.record_hypothetical_fill("intent", "initial", 2, D("50"))
                    before = book.snapshot()
                    token = book.begin_reconciliation()
                    self.assertIsNotNone(token)
                    with sqlite3.connect(path) as db:
                        db.execute("UPDATE book_meta SET value='wrong-session' WHERE key='session_id'")
                    with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                        if operation == "fill":
                            book.record_hypothetical_fill("intent", "new", 1, D("50"))
                        elif operation == "sell":
                            book.record_hypothetical_sell("new", "SPY", 1, D("50"), allow_halted=True)
                        else:
                            book.cancel_remaining("intent")
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute(
                            "SELECT state,token FROM reconciliation_guard").fetchone(), ("FATAL", None))
                        db.execute("UPDATE book_meta SET value=? WHERE key='session_id'", (SESSION,))
                    with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
                        book.finish_reconciliation(token, fatal=False)
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                finally:
                    book.close()
                reopened = OfflineReservations(path, session_id=SESSION)
                try:
                    self.assertEqual(reopened.snapshot(), replace(before, halted=True))
                finally:
                    reopened.close()

    def test_guard_status_validates_book_and_invalidates_clean_on_corruption(self):
        self.assertFalse(self.book.reconciliation_guarded())
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        observer = OfflineReservations(self.path, session_id=SESSION)
        try:
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE book_meta SET value='wrong-session' WHERE key='session_id'")
            with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                observer.reconciliation_guarded()
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute(
                    "SELECT state,token FROM reconciliation_guard").fetchone(),
                    ("FATAL", None))
                db.execute("UPDATE book_meta SET value=? WHERE key='session_id'", (SESSION,))
            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
                self.book.finish_reconciliation(token, fatal=False)
        finally:
            observer.close()
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
        finally:
            reopened.close()


    def test_matching_reopen_quarantines_corrupt_accounting_during_check(self):
        before = self.book.snapshot()
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        # Valid-looking but financially inconsistent cash, not a mismatch
        # between the requested and persisted session or policy identity.
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE book_meta SET value='99999.99' WHERE key='cash'")
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            OfflineReservations(self.path, session_id=SESSION)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("FATAL", None))
            self.assertEqual(db.execute(
                "SELECT value FROM book_meta WHERE key='cash'").fetchone()[0],
                "99999.99")
            db.execute("UPDATE book_meta SET value=? WHERE key='cash'",
                       (str(before.cash),))
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            self.book.finish_reconciliation(token, fatal=False)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            self.assertTrue(reopened.reconciliation_guarded())
        finally:
            reopened.close()

    def test_mismatched_reopen_cannot_invalidate_valid_check(self):
        before = self.book.snapshot()
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        with self.assertRaisesRegex(ValueError, "BOOK_REOPEN_MISMATCH"):
            OfflineReservations(self.path, session_id="2026-11-03")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))
        self.assertFalse(self.book.finish_reconciliation(token, fatal=False))
        self.assertEqual(self.book.snapshot(), before)


    def test_clear_corruption_quarantine_survives_repair_and_restart(self):
        # Each entry path begins with an independent, valid CLEAR book.
        for operation in ("snapshot", "status", "begin", "reopen", "reserve", "halt"):
            with self.subTest(operation=operation):
                path = Path(self.tmp.name) / ("clear-" + operation + ".sqlite")
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    before = book.snapshot()
                    self.assertFalse(book.reconciliation_guarded())
                    with sqlite3.connect(path) as db:
                        db.execute("UPDATE book_meta SET value='99999.99' WHERE key='cash'")
                    with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                        if operation == "snapshot":
                            book.snapshot()
                        elif operation == "status":
                            book.reconciliation_guarded()
                        elif operation == "begin":
                            book.begin_reconciliation()
                        elif operation == "reopen":
                            OfflineReservations(path, session_id=SESSION)
                        elif operation == "halt":
                            book.halt()
                        else:
                            account = PaperAccount(D("100000"), D("100000"),
                                                   before.cash, D("0"), SESSION)
                            book.reserve_buy("intent", account,
                                             BuyProposal("SPY", D("2"), D("50"), D("45")),
                                             reconciled=True)
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute(
                            "SELECT state,token FROM reconciliation_guard").fetchone(),
                            ("FATAL", None))
                        self.assertEqual(db.execute(
                            "SELECT value FROM book_meta WHERE key='cash'").fetchone(),
                            ("99999.99",))
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM buy_intents").fetchone()[0], 0)
                        db.execute("UPDATE book_meta SET value=? WHERE key='cash'",
                                   (str(before.cash),))
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                    self.assertIsNone(book.begin_reconciliation())
                finally:
                    book.close()
                reopened = OfflineReservations(path, session_id=SESSION)
                try:
                    self.assertTrue(reopened.reconciliation_guarded())
                    self.assertEqual(reopened.snapshot(), replace(before, halted=True))
                    self.assertTrue(reopened.finish_reconciliation(None, fatal=False))
                finally:
                    reopened.close()

    def test_manual_halt_cannot_acknowledge_missing_flag(self):
        before = self.book.snapshot()
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM book_meta WHERE key='halted'")
        # Previously halt() updated zero rows and returned success.
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.book.halt()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("FATAL", None))
            self.assertIsNone(db.execute(
                "SELECT value FROM book_meta WHERE key='halted'").fetchone())
            db.execute("INSERT INTO book_meta(key,value) VALUES('halted','0')")
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            self.book.finish_reconciliation(token, fatal=False)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
        finally:
            reopened.close()

    def test_tokenless_clean_completion_validates_before_reporting_guard(self):
        for checking in (False, True):
            with self.subTest(checking=checking):
                path = Path(self.tmp.name) / f"tokenless-{checking}.sqlite"
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    before = book.snapshot()
                    token = book.begin_reconciliation() if checking else None
                    self.assertEqual(
                        book.finish_reconciliation(None, fatal=False), checking)
                    with sqlite3.connect(path) as db:
                        expected = ("CHECKING", token) if checking else ("CLEAR", None)
                        self.assertEqual(db.execute(
                            "SELECT state,token FROM reconciliation_guard").fetchone(),
                            expected)
                        db.execute("UPDATE book_meta SET value='99999.99' WHERE key='cash'")
                    with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
                        book.finish_reconciliation(None, fatal=False)
                    with sqlite3.connect(path) as db:
                        self.assertEqual(db.execute(
                            "SELECT state,token FROM reconciliation_guard").fetchone(),
                            ("FATAL", None))
                        self.assertEqual(db.execute(
                            "SELECT value FROM book_meta WHERE key='cash'").fetchone(),
                            ("99999.99",))
                        db.execute("UPDATE book_meta SET value=? WHERE key='cash'",
                                   (str(before.cash),))
                    if token is not None:
                        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
                            book.finish_reconciliation(token, fatal=False)
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                finally:
                    book.close()
                reopened = OfflineReservations(path, session_id=SESSION)
                try:
                    self.assertTrue(reopened.finish_reconciliation(None, fatal=False))
                    self.assertEqual(reopened.snapshot(), replace(before, halted=True))
                finally:
                    reopened.close()
