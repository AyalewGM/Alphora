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
        for cut, expected_guard in (("before", "CHECKING"), ("after", "FATAL")):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bp, lp = root / "book.sqlite", root / "ledger.sqlite"
                book = OfflineReservations(bp, session_id=SESSION)
                ledger = OrderLedger(lp, session_id=SESSION)
                try:
                    runner = PaperSessionRunner(
                        book=book, ledger=ledger, adapter=PaperBrokerAdapter(),
                        take_profit_pct=D("50"))
                    first = runner.run((day(),))
                    self.assertIn("ENTRY:SPY:ACKED", first.days[0].actions)
                    prior_book, prior_orders = book.snapshot(), ledger.orders()
                    self.assertFalse(prior_book.halted)
                    self.assertTrue(prior_orders)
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
                    if cut == "before":
                        self.assertRegex(token, r"^[0-9a-f]{32}$")
                    else:
                        self.assertIsNone(token)
                for _ in range(2):
                    book = OfflineReservations(bp, session_id=SESSION)
                    ledger = OrderLedger(lp, session_id=SESSION)
                    try:
                        self.assertTrue(book.reconciliation_guarded())
                        self.assertTrue(book.snapshot().halted)
                        self.assertEqual(replace(book.snapshot(), halted=False),
                                         prior_book)
                        self.assertEqual(ledger.orders(), prior_orders)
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
                    finally:
                        book.close()
                        ledger.close()


if __name__ == "__main__":
    unittest.main()
