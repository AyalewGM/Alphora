"""Runner settlement refusals must retain a durable BUY veto (#42)."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 21, tzinfo=timezone.utc)


def session(price, *, entry=False):
    return SessionDay(
        SESSION, NOW, {"SPY": Bar(date(2026, 11, 2), *([D(price)] * 4), 1000)},
        {"SPY": SessionSignal("WATCHLIST", "VERIFIED")} if entry else {})


class RunnerSettlementGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "book.sqlite"
        self.book = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(Path(self.tmp.name) / "orders.sqlite",
                                  session_id=SESSION)
        self.addCleanup(self.ledger.close)
        self.venue = PaperBrokerAdapter()

    def runner(self):
        return PaperSessionRunner(book=self.book, ledger=self.ledger,
                                  adapter=self.venue, take_profit_pct=D("100"))

    def assert_guarded(self, *, terminal=False):
        with sqlite3.connect(self.path) as db:
            guard = db.execute("SELECT state FROM reconciliation_guard").fetchone()
            halt = db.execute("SELECT value FROM book_meta WHERE key='halted'").fetchone()
        self.assertEqual(guard, ("CHECKING",))
        self.assertEqual(halt, ("1" if terminal else "0",))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
            self.assertIsNone(reopened.begin_reconciliation())
        finally:
            reopened.close()

    def test_refused_advance_at_loss_boundary_retains_guard(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("90000"))
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        self.assertEqual(before.cash + D("40") * 200, D("98000"))
        orders = self.ledger.orders()
        runner = self.runner()

        def refuse(*args, **kwargs):
            self.assertTrue(self.book.reconciliation_guarded())
            raise RuntimeError("SYNTHETIC_ARCHIVE_REFUSAL")

        runner._mgr.advance = refuse
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_ARCHIVE_REFUSAL"):
            runner.run((session("40", entry=True),))
        # CLEAN startup sees the loss before an archive refusal can hide it.
        self.assert_guarded(terminal=True)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        retry = self.runner().run((session("50", entry=True),))
        self.assertTrue(retry.halted)
        self.assertEqual(self.ledger.orders(), orders)

    def test_interrupted_final_advance_preserves_accepted_buy_for_settlement(self):
        runner = self.runner()
        original = runner._mgr.advance
        calls = 0

        def interrupt(marks, *, at):
            nonlocal calls
            calls += 1
            self.assertTrue(self.book.reconciliation_guarded())
            if calls == 3:
                raise SystemExit("synthetic interruption")
            return original(marks, at=at)

        runner._mgr.advance = interrupt
        with self.assertRaises(SystemExit):
            runner.run((session("50", entry=True),))
        self.assert_guarded()
        order, = self.ledger.orders()
        self.assertEqual(order.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("10000"))
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), SESSION)
        proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            self.book.reserve_buy("new-buy", account, proposal, reconciled=True)
        # This is explicit supervised settlement of the already accepted
        # synthetic BUY; the durable guard must not reject its receipt.
        original({"SPY": D("50")}, at=NOW)
        self.assertEqual(self.ledger.get(order.client_order_id).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D("90000"))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 200, D("10000")),))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assert_guarded()


    def test_clean_settlement_persists_loss_before_releasing_guard(self):
        self.runner().run((session("50", entry=True),))
        runner = self.runner()
        original = self.book.finish_reconciliation
        calls = 0

        def interrupt(token, *, fatal):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.assertFalse(fatal)
                with sqlite3.connect(self.path) as db:
                    state = db.execute("SELECT state FROM reconciliation_guard").fetchone()
                    halted = db.execute("SELECT value FROM book_meta WHERE key='halted'").fetchone()
                self.assertEqual(state, ("CHECKING",))
                self.assertEqual(halted, ("1",))
                raise SystemExit("after loss before guard release")
            return original(token, fatal=fatal)

        self.book.finish_reconciliation = interrupt
        with self.assertRaises(SystemExit):
            runner.run((session("40", entry=True),))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertTrue(reopened.reconciliation_guarded())
            account = PaperAccount(D("98000"), D("100000"), D("90000"), D("-2000"), SESSION)
            proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.reserve_buy("blocked", account, proposal, reconciled=True)
        finally:
            reopened.close()

    def test_clean_settlement_loss_observer_failure_retains_guard(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        runner = self.runner()

        def refuse(account, *, reconciled=False):
            self.assertTrue(reconciled)
            self.assertTrue(self.book.reconciliation_guarded())
            self.assertEqual(account.equity, D("98000"))
            raise RuntimeError("SYNTHETIC_LOSS_OBSERVER_FAILURE")

        self.book.observe_daily_loss = refuse
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_LOSS_OBSERVER_FAILURE"):
            runner.run((session("40", entry=True),))
        self.assert_guarded()
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))

    def test_clean_startup_persists_loss_before_first_guard_release(self):
        self.runner().run((session("50", entry=True),))
        runner = self.runner()
        original = self.book.finish_reconciliation

        def interrupt(token, *, fatal):
            self.assertFalse(fatal)
            self.assertFalse(original(token, fatal=fatal))
            raise SystemExit("after startup guard release")

        self.book.finish_reconciliation = interrupt
        with self.assertRaisesRegex(SystemExit, "after startup guard release"):
            runner.run((session("40", entry=True),))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertFalse(reopened.reconciliation_guarded())
            self.assertTrue(reopened.snapshot().halted)
            self.assertEqual(reopened.snapshot().cash, D("90000"))
        finally:
            reopened.close()

    def test_real_startup_warn_halts_before_clear_without_certifying_mark(self):
        from alphora.reconcile import reconcile
        # Flat initial book: no held-instrument mark receipt is necessary
        # for this book-only reservation. Do not bypass the risk gate.
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), SESSION)
        proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
        # Genuine WARN: a book-only reservation (no ledger or venue order).
        self.book.reserve_buy("unlinked", account, proposal, reconciled=True)
        before = self.book.snapshot()
        certificate = reconcile(self.book, self.ledger, self.venue, at=NOW)
        self.assertEqual(certificate.status, "WARN")
        self.assertIn("UNLINKED_RESERVATION", {d.kind for d in certificate.diffs})
        original = self.book.finish_reconciliation

        def reject_untrusted_mark(*args, **kwargs):
            self.fail("WARN must not certify the book mark as reconciled")

        def interrupt(token, *, fatal):
            self.assertFalse(fatal)
            self.assertFalse(original(token, fatal=fatal))
            raise SystemExit("after WARN guard release")

        self.book.observe_daily_loss = reject_untrusted_mark
        self.book.finish_reconciliation = interrupt
        with self.assertRaisesRegex(SystemExit, "after WARN guard release"):
            self.runner().run((session("50", entry=True),))
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertFalse(reopened.reconciliation_guarded())
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            # An independent connection using an earlier account, including
            # the otherwise idempotent same-intent retry, cannot reserve BUYs.
            for ident in ("unlinked", "new-buy"):
                with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                    reopened.reserve_buy(ident, account, proposal, reconciled=True)
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
        finally:
            reopened.close()

    def test_real_settlement_warn_veto_survives_clear(self):
        from alphora.reconcile import reconcile
        self.runner().run((session("50", entry=True),))
        runner = self.runner()
        account = PaperAccount(D("100000"), D("100000"), D("90000"), D(0), SESSION)
        proposal = BuyProposal("QQQ", D(1), D("50"), D("45"))
        # The fixture introduces a genuine transient cash-drift WARN only
        # within the settled certificate; it does not alter financial cash.
        original_snapshot = self.venue.account_snapshot
        original_finish = self.book.finish_reconciliation

        def settle():
            self.assertTrue(self.book.reconciliation_guarded())
            self.venue.account_snapshot = lambda: replace(
                original_snapshot(), cash=D("90000.01"))

        def interrupt(token, *, fatal):
            self.assertFalse(fatal)
            self.assertFalse(original_finish(token, fatal=fatal))
            raise SystemExit("after settlement WARN clear")

        self.book.finish_reconciliation = interrupt
        before = self.book.snapshot()
        with self.assertRaisesRegex(SystemExit, "after settlement WARN clear"):
            runner._reconcile_observed(at=NOW, settle=settle, loss_marks={"SPY": D("50")})
        self.assertEqual(reconcile(self.book, self.ledger, self.venue, at=NOW).status, "WARN")
        self.venue.account_snapshot = original_snapshot
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertFalse(reopened.reconciliation_guarded())
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.reserve_buy("stale-buy", account, proposal, reconciled=True)
        finally:
            reopened.close()

    def test_nonowner_reconciliation_does_not_run_settlement(self):
        other = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        before = self.book.snapshot()
        before_venue = self.venue.account_snapshot()
        before_orders = self.ledger.orders()
        runner = self.runner()

        def forbidden():
            self.fail("nonowner must not perform settlement")

        cert = runner._reconcile_observed(
            at=NOW, loss_marks={"SPY": D("50")}, settle=forbidden)
        self.assertEqual(cert.status, "CLEAN")
        self.assertTrue(runner._fatal_recon_seen)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.venue.account_snapshot(), before_venue)
        self.assertEqual(self.ledger.orders(), before_orders)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))
        # Only the original owner may release this particular token.
        self.assertFalse(other.finish_reconciliation(token, fatal=False))

    def test_latched_nonowner_reacquires_at_loss_boundary(self):
        # Establish a real settled position before a second connection
        # obtains the guard; no fabricated mark or book balances.
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("90000"))
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        other = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        runner = self.runner()
        self.assertTrue(runner._fatal_recon_seen)
        self.assertFalse(other.finish_reconciliation(token, fatal=False))
        self.assertFalse(self.book.snapshot().halted)
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()

        def forbidden(*args, **kwargs):
            self.fail("locally quarantined runner must not advance the venue")

        runner._mgr.advance = forbidden
        report = runner.run((session("40", entry=True),))
        self.assertTrue(report.halted)
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)
        # A real $98k mark must durably trip the session loss halt, and
        # the locally latched quarantine must not be published as CLEAR.
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.terminal_halted())
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertIsNone(reopened.begin_reconciliation())
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute(
                    "SELECT state,token FROM reconciliation_guard").fetchone(),
                    ("FATAL", None))
            account = PaperAccount(D("98000"), D("100000"),
                                   D("90000"), D("-2000"), SESSION)
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.reserve_buy("new-buy", account,
                                     BuyProposal("QQQ", D(1), D("50"), D("45")),
                                     reconciled=True)
        finally:
            reopened.close()

    def test_latched_fatal_does_not_run_runner_settlement(self):
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        self.assertTrue(self.book.finish_reconciliation(token, fatal=True))
        before = self.book.snapshot()
        before_venue = self.venue.account_snapshot()
        runner = self.runner()

        def forbidden():
            self.fail("FATAL runner must not perform settlement")

        cert = runner._reconcile_observed(
            at=NOW, loss_marks={"SPY": D("50")}, settle=forbidden)
        self.assertEqual(cert.status, "CLEAN")
        self.assertTrue(runner._fatal_recon_seen)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.venue.account_snapshot(), before_venue)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertIsNone(reopened.begin_reconciliation())
            self.assertEqual(reopened.snapshot(), before)
        finally:
            reopened.close()

    def test_halted_acked_buy_refuses_advance_before_venue_mutation(self):
        from alphora.reconcile import reconcile
        runner = self.runner()
        original = runner._reconcile_observed
        settlements = 0

        def interrupt(*, at, loss_marks, settle=None):
            nonlocal settlements
            if settle is not None:
                settlements += 1
                if settlements == 3:
                    raise SystemExit("before final settlement")
            return original(at=at, loss_marks=loss_marks, settle=settle)

        runner._reconcile_observed = interrupt
        with self.assertRaisesRegex(SystemExit, "before final settlement"):
            runner.run((session("50", entry=True),))
        order, = self.ledger.orders()
        self.assertEqual(order.status, "ACKED")
        self.assertFalse(self.book.reconciliation_guarded())
        before = self.book.snapshot()
        self.assertFalse(before.halted)
        self.assertEqual(before.reserved_cash, D("10000"))
        venue_order = self.venue.order_status(order.broker_order_id)
        self.assertEqual(venue_order.status, "ACCEPTED")
        self.assertEqual(tuple(self.venue.fills(order.broker_order_id)), ())
        self.assertEqual(reconcile(self.book, self.ledger, self.venue,
                                   at=NOW).status, "CLEAN")

        # Genuine cash-drift WARN with an existing marketable ACKed BUY.
        venue_snapshot = self.venue.account_snapshot
        self.venue.account_snapshot = lambda: replace(
            venue_snapshot(), cash=D("100000.01"))
        certificate = reconcile(self.book, self.ledger, self.venue, at=NOW)
        self.assertEqual(certificate.status, "WARN")
        self.assertIn("CASH_DRIFT", {d.kind for d in certificate.diffs})
        with self.assertRaisesRegex(RuntimeError,
                                    "HALTED_BUY_SETTLEMENT_REQUIRES_RECOVERY"):
            self.runner().run((session("50", entry=True),))
        self.venue.account_snapshot = venue_snapshot
        self.assertEqual(self.venue.order_status(order.broker_order_id), venue_order)
        self.assertEqual(tuple(self.venue.fills(order.broker_order_id)), ())
        self.assertEqual(tuple(self.ledger.orders()), (order,))
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assert_guarded(terminal=True)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.terminal_halted())
            self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.record_hypothetical_fill(
                    order.client_order_id, "unwitnessed-fill", 1, D("50"))
        finally:
            reopened.close()

    def test_ignored_terminal_halt_write_retains_checking_at_loss_boundary(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("90000"))
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()
        # Simulate a database write that reports no exception but does not
        # change the durable loss flag. CHECKING alone is not a halt receipt.
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER ignore_loss_halt BEFORE UPDATE ON book_meta
                WHEN NEW.key='halted' AND NEW.value='1'
                BEGIN SELECT RAISE(IGNORE); END""")
        runner = self.runner()

        def forbidden(*args, **kwargs):
            self.fail("failed halt persistence must prevent venue advancement")

        runner._mgr.advance = forbidden
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALT_WRITE_MISMATCH"):
            runner.run((session("40", entry=True),))
        self.assert_guarded()
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER ignore_loss_halt")
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            account = PaperAccount(D("98000"), D("100000"), D("90000"),
                                   D("-2000"), SESSION)
            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                reopened.reserve_buy("new-buy", account,
                                     BuyProposal("QQQ", D(1), D("50"), D("45")),
                                     reconciled=True)
        finally:
            reopened.close()

    def test_ignored_guard_acquisition_never_invokes_settlement(self):
        runner = self.runner()
        before = self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER ignore_checking BEFORE UPDATE
                ON reconciliation_guard WHEN NEW.state='CHECKING'
                BEGIN SELECT RAISE(IGNORE); END""")

        def forbidden():
            self.fail("unconfirmed guard must not authorize settlement")

        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_WRITE_MISMATCH"):
            runner._reconcile_observed(at=NOW, loss_marks={"SPY": D("50")},
                                       settle=forbidden)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger.orders(), ())
        # The failed write has not created a durable guard; do not claim
        # protection against arbitrary writes or authorize another runner.
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CLEAR", None))

    def test_ignored_fatal_write_preserves_existing_checking(self):
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER ignore_fatal BEFORE UPDATE
                ON reconciliation_guard WHEN NEW.state='FATAL'
                BEGIN SELECT RAISE(IGNORE); END""")
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_WRITE_MISMATCH"):
            self.book.finish_reconciliation(token, fatal=True)
        self.assert_guarded()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))

    def test_reverted_guard_acquisition_never_invokes_settlement(self):
        runner = self.runner()
        before = self.book.snapshot()
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()
        # A rowcount of one alone cannot prove that CHECKING persisted.
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER revert_checking AFTER UPDATE
                ON reconciliation_guard WHEN NEW.state='CHECKING'
                BEGIN UPDATE reconciliation_guard SET state=OLD.state,
                    token=OLD.token WHERE id=NEW.id; END""")

        def forbidden():
            self.fail("reverted guard must not authorize settlement")

        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_WRITE_MISMATCH"):
            runner._reconcile_observed(at=NOW, loss_marks={"SPY": D("50")},
                                       settle=forbidden)
        self.assertEqual(self.book.snapshot(), before)
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertFalse(reopened.reconciliation_guarded())
            self.assertEqual(reopened.snapshot(), before)
        finally:
            reopened.close()

    def test_guard_release_cannot_rewrite_terminal_halt(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()
        # A successful CLEAR update must not silently erase the loss halt.
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER clear_erases_halt AFTER UPDATE
                ON reconciliation_guard WHEN NEW.state='CLEAR'
                BEGIN UPDATE book_meta SET value='0' WHERE key='halted'; END""")
        runner = self.runner()

        def forbidden(*args, **kwargs):
            self.fail("failed guard release must prevent venue advancement")

        runner._mgr.advance = forbidden
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_WRITE_MISMATCH"):
            runner.run((session("40", entry=True),))
        self.assert_guarded(terminal=True)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)

    def test_terminal_halt_write_cannot_release_guard(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER halt_releases_guard AFTER UPDATE
                ON book_meta WHEN NEW.key='halted' AND NEW.value='1'
                BEGIN UPDATE reconciliation_guard SET state='CLEAR',token=NULL
                WHERE id=1; END""")
        runner = self.runner()

        def forbidden(*args, **kwargs):
            self.fail("failed halt persistence must prevent venue advancement")

        runner._mgr.advance = forbidden
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALT_WRITE_MISMATCH"):
            runner.run((session("40", entry=True),))
        self.assert_guarded()
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)

    def test_protective_sell_cannot_erase_terminal_loss_halt(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.cash, D("90000"))
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        account = PaperAccount(D("98000"), D("100000"), D("90000"),
                               D("-2000"), SESSION)
        self.book.observe_daily_loss(account, reconciled=True)
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        before = self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER sell_cash_erases_halt AFTER UPDATE
                ON book_meta WHEN NEW.key='cash'
                BEGIN UPDATE book_meta SET value='0' WHERE key='halted'; END""")
        with self.assertRaisesRegex(ValueError, "ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH"):
            self.book.record_hypothetical_sell(
                "protective-receipt", "SPY", 200, D("40"), allow_halted=True)
        self.assertEqual(self.book.snapshot(), before)
        self.assert_guarded(terminal=True)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM hypothetical_sells").fetchone(), (0,))
            db.execute("DROP TRIGGER sell_cash_erases_halt")
        # The same receipt can settle once the faulty write is removed.
        settled = self.book.record_hypothetical_sell(
            "protective-receipt", "SPY", 200, D("40"), allow_halted=True)
        self.assertEqual(settled.cash, D("98000"))
        self.assertEqual(settled.positions, ())
        self.assertTrue(self.book.terminal_halted())
        self.assert_guarded(terminal=True)

    def test_accepted_buy_fill_cannot_release_reconciliation_guard(self):
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D("0"), SESSION)
        self.book.reserve_buy("accepted", account,
                              BuyProposal("SPY", D(1), D("50"), D("45")),
                              reconciled=True)
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        before = self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER fill_cash_releases_guard AFTER UPDATE
                ON book_meta WHEN NEW.key='cash'
                BEGIN UPDATE reconciliation_guard SET state='CLEAR',token=NULL
                WHERE id=1; END""")
        with self.assertRaisesRegex(ValueError, "ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH"):
            self.book.record_hypothetical_fill("accepted", "fill-receipt", 1, D("50"))
        self.assertEqual(self.book.snapshot(), before)
        self.assert_guarded()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM hypothetical_fills").fetchone(), (0,))
            db.execute("DROP TRIGGER fill_cash_releases_guard")
        # No lost receipt or duplicated cash debit on supervised retry.
        settled = self.book.record_hypothetical_fill(
            "accepted", "fill-receipt", 1, D("50"))
        self.assertEqual(settled.cash, D("99950"))
        self.assertEqual(settled.positions, (("SPY", 1, D("50")),))
        self.assertEqual(self.book.record_hypothetical_fill(
            "accepted", "fill-receipt", 1, D("50")), settled)
        self.assert_guarded()

    def test_reservation_insert_cannot_silently_halt_book(self):
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D("0"), SESSION)
        before = self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER reserve_sets_halt AFTER INSERT
                ON buy_intents
                BEGIN UPDATE book_meta SET value='1' WHERE key='halted'; END""")
        with self.assertRaisesRegex(ValueError, "ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH"):
            self.book.reserve_buy("reserve-retry", account,
                                  BuyProposal("SPY", D(1), D("50"), D("45")),
                                  reconciled=True)
        reopened = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertEqual(reopened.snapshot(), before)
            self.assertFalse(reopened.terminal_halted())
        finally:
            reopened.close()
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER reserve_sets_halt")
        settled = self.book.reserve_buy("reserve-retry", account,
                                         BuyProposal("SPY", D(1), D("50"), D("45")),
                                         reconciled=True)
        self.assertEqual(settled.reserved_cash, D("50"))

    def test_cancel_cannot_release_guard_or_erase_halt(self):
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D("0"), SESSION)
        self.book.reserve_buy("cancel-retry", account,
                              BuyProposal("SPY", D(1), D("50"), D("45")),
                              reconciled=True)
        self.book.halt()
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        before = self.book.snapshot()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER cancel_erases_safety AFTER UPDATE
                ON buy_intents WHEN NEW.status='CANCELLED'
                BEGIN
                    UPDATE book_meta SET value='0' WHERE key='halted';
                    UPDATE reconciliation_guard SET state='CLEAR',token=NULL WHERE id=1;
                END""")
        with self.assertRaisesRegex(ValueError, "ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH"):
            self.book.cancel_remaining("cancel-retry")
        self.assertEqual(self.book.snapshot(), before)
        self.assert_guarded(terminal=True)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", token))
            db.execute("DROP TRIGGER cancel_erases_safety")
        settled = self.book.cancel_remaining("cancel-retry")
        self.assertEqual(settled.reserved_cash, D("0"))
        self.assertEqual(settled.cash, before.cash)
        self.assertEqual(self.book.cancel_remaining("cancel-retry"), settled)
        self.assert_guarded(terminal=True)

    def test_nonowner_clean_reconciliation_vetoes_new_protective_exit(self):
        self.runner().run((session("50", entry=True),))
        before = self.book.snapshot()
        self.assertEqual(before.positions, (("SPY", 200, D("10000")),))
        orders = self.ledger.orders()
        venue = self.venue.account_snapshot()
        runner = self.runner()
        rival = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(rival.close)
        finish = self.book.finish_reconciliation
        rival_tokens = []

        def acquire_after_startup(token, *, fatal):
            result = finish(token, fatal=fatal)
            if not rival_tokens:
                self.assertFalse(result)
                other = rival.begin_reconciliation()
                self.assertIsNotNone(other)
                rival_tokens.append(other)
            return result

        self.book.finish_reconciliation = acquire_after_startup

        def forbidden(*args, **kwargs):
            self.fail("nonowner runner must not dispatch a new protective SELL")

        runner._mgr.execute_exit = forbidden
        report = runner.run((session("40"),))
        self.assertTrue(report.halted)
        self.assertTrue(runner._fatal_recon_seen)
        self.assertIn("EXIT_VETO:SPY:FATAL_RECONCILIATION",
                      report.days[0].actions)
        self.assertEqual(self.book.snapshot(), replace(before, halted=True))
        self.assertEqual(self.ledger.orders(), orders)
        self.assertEqual(self.venue.account_snapshot(), venue)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT state,token FROM reconciliation_guard").fetchone(),
                ("CHECKING", rival_tokens[0]))
        self.assert_guarded(terminal=True)
