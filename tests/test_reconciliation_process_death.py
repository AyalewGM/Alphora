"""Actual child process death at the existing one-session FATAL guard boundary.

Synthetic only: no live adapter, rollover, or authorization to run unattended.
"""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal
from alphora.session_equity import SessionEquityCheckpoint

SESSION = "2026-11-02"


def day():
    mark = D("50")
    return SessionDay(
        SESSION, datetime(2026, 11, 2, 21, tzinfo=timezone.utc),
        {"SPY": Bar(date(2026, 11, 2), mark, mark, mark, mark, 1000)},
        {"SPY": SessionSignal("WATCHLIST", "VERIFIED")},
    )


# Start a genuinely fresh interpreter with a cold, disconnected venue.
# Exit only after the runner has actually observed FATAL, not merely after
# calling begin_reconciliation. No cleanup/finally handler can run.
CHILD = """
import os
import sys
from datetime import date, datetime, timezone
from decimal import Decimal as D
from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal

book_path, ledger_path, session, cut = sys.argv[1:]
book = OfflineReservations(book_path, session_id=session)
ledger = OrderLedger(ledger_path, session_id=session)
runner = PaperSessionRunner(book=book, ledger=ledger,
                            adapter=PaperBrokerAdapter(), take_profit_pct=D("50"))
finish = book.finish_reconciliation
def die(token, *, fatal):
    if token is None or fatal is not True:
        os._exit(74)
    if cut == "after":
        if finish(token, fatal=fatal) is not True:
            os._exit(75)
    elif cut in ("owner_before", "owner_after"):
        # Test-only composition: the legacy runner has already committed
        # CHECKING before discovering FATAL. Do not clear that guard even
        # if the later checkpoint owner's provisional work rolls back.
        from alphora._scoped_financial_transaction import _scoped_financial_write
        from alphora.session_equity import SessionEquityCheckpoint
        db = book._db
        if db.execute("SELECT state,token FROM reconciliation_guard WHERE id=1"
                      ).fetchone() != ("CHECKING", token):
            os._exit(77)
        checkpoint = SessionEquityCheckpoint(db)
        with _scoped_financial_write(
            db, {"book": book._snapshot,
                 "checkpoint": checkpoint._snapshot_in_transaction},
            {"book": (), "checkpoint": ("session_equity_checkpoint",
                                       "session_equity_halt_events")},
        ) as tx:
            if not tx.check(book._snapshot).halted:
                os._exit(78)
            result = tx.apply("checkpoint", checkpoint._halt_in_transaction,
                              reason="FATAL")
            if not result.halted or result.permanent_veto_reason != "FATAL":
                os._exit(79)
            if cut == "owner_before":
                os._exit(73)
        # Deliberately die after owner commit but before a legacy verdict
        # commit. CHECKING must still conservatively veto admission.
    os._exit(73)
book.finish_reconciliation = die
mark = D("50")
runner.run((SessionDay(
    session, datetime(2026, 11, 2, 21, tzinfo=timezone.utc),
    {"SPY": Bar(date(2026, 11, 2), mark, mark, mark, mark, 1000)},
    {"SPY": SessionSignal("WATCHLIST", "VERIFIED")},
),))
os._exit(76)
"""


class ReconciliationProcessDeathTests(unittest.TestCase):
    def test_process_death_before_and_after_fatal_verdict_commit(self):
        self._exercise_cuts((("before", "CHECKING"), ("after", "FATAL")))

    def test_process_death_during_owner_fatal_checkpoint_commit(self):
        # This composes actual components only at the test hook; it is not
        # a new runtime call site or authorization to use multi-session OMS.
        self._exercise_cuts((("owner_before", "CHECKING"),
                             ("owner_after", "CHECKING")))

    def _exercise_cuts(self, cuts):
        for cut, expected_guard in cuts:
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bp, lp = root / "book.sqlite", root / "ledger.sqlite"
                book = OfflineReservations(bp, session_id=SESSION)
                ledger = OrderLedger(lp, session_id=SESSION)
                try:
                    if cut.startswith("owner_"):
                        # A fresh disposable book, before the first simulated
                        # action. No retrofit of an existing portfolio.
                        checkpoint = SessionEquityCheckpoint(book._db)
                        genesis = checkpoint.bootstrap(
                            SESSION, D("100000"), "a" * 64,
                            proven_new_book=True)
                        self.assertFalse(genesis.halted)
                    runner = PaperSessionRunner(
                        book=book, ledger=ledger, adapter=PaperBrokerAdapter(),
                        take_profit_pct=D("50"))
                    first = runner.run((day(),))
                    self.assertIn("ENTRY:SPY:ACKED", first.days[0].actions)
                    prior_book, prior_orders = book.snapshot(), ledger.orders()
                    self.assertFalse(prior_book.halted)
                    self.assertTrue(prior_orders)
                    prior_fills = {order.client_order_id:
                                   ledger.fills(order.client_order_id)
                                   for order in prior_orders}
                finally:
                    book.close()
                    ledger.close()

                child = subprocess.run(
                    [sys.executable, "-c", CHILD, str(bp), str(lp), SESSION, cut],
                    capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                # Inspect committed guard before the next reconciliation can
                # change CHECKING to FATAL; no book/ledger mutation is hidden.
                with sqlite3.connect(bp) as db:
                    state, token = db.execute(
                        "SELECT state, token FROM reconciliation_guard WHERE id=1"
                    ).fetchone()
                    self.assertEqual(state, expected_guard)
                    if expected_guard == "CHECKING":
                        self.assertRegex(token, r"^[0-9a-f]{32}$")
                    else:
                        self.assertIsNone(token)
                if cut.startswith("owner_"):
                    with sqlite3.connect(bp, isolation_level=None) as db:
                        after = SessionEquityCheckpoint(db).snapshot()
                        if cut == "owner_before":
                            self.assertEqual(after, genesis)
                        else:
                            self.assertTrue(after.halted)
                            self.assertEqual(after.permanent_veto_reason, "FATAL")
                            self.assertEqual(after.revision, genesis.revision + 1)
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(),
                                         ("ok",))
                    db.close()
                for _ in range(2):
                    book = OfflineReservations(bp, session_id=SESSION)
                    ledger = OrderLedger(lp, session_id=SESSION)
                    try:
                        self.assertTrue(book.reconciliation_guarded())
                        self.assertTrue(book.snapshot().halted)
                        self.assertEqual(replace(book.snapshot(), halted=False),
                                         prior_book)
                        self.assertEqual(ledger.orders(), prior_orders)
                        self.assertEqual({order.client_order_id:
                                          ledger.fills(order.client_order_id)
                                          for order in prior_orders}, prior_fills)
                        if cut.startswith("owner_"):
                            self.assertEqual(
                                SessionEquityCheckpoint(book._db).snapshot(), after)
                        venue = PaperBrokerAdapter()
                        replay = PaperSessionRunner(
                            book=book, ledger=ledger, adapter=venue,
                            take_profit_pct=D("50")).run((day(),))
                        self.assertTrue(replay.halted)
                        self.assertEqual(replay.days[0].recon_status, "FATAL")
                        self.assertFalse(any(a.startswith(("ENTRY:", "EXIT:"))
                                             for a in replay.days[0].actions))
                        self.assertEqual(venue.positions(), ())
                        self.assertEqual(venue.open_orders(), ())
                        self.assertEqual(replace(book.snapshot(), halted=False),
                                         prior_book)
                        self.assertEqual(ledger.orders(), prior_orders)
                        self.assertEqual({order.client_order_id:
                                          ledger.fills(order.client_order_id)
                                          for order in prior_orders}, prior_fills)
                        if cut.startswith("owner_"):
                            self.assertEqual(
                                SessionEquityCheckpoint(book._db).snapshot(), after)
                    finally:
                        book.close()
                        ledger.close()


if __name__ == "__main__":
    unittest.main()
