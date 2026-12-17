"""Regression: a halt write must not silently change other financial rows."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

from alphora.offline_portfolio_mark import SourceQuote
from alphora.offline_portfolio_observer import observe_offline_portfolio_mark
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount, INITIAL_EQUITY

SESSION = "2026-11-09"
NOW = datetime(2026, 11, 9, 10, tzinfo=ZoneInfo("America/New_York"))


class HaltWriteSideEffectsTests(unittest.TestCase):
    def test_halt_paths_reject_extra_mutations_and_preserve_guard(self):
        for method in ("manual", "account", "quote"):
            for effect in ("cash", "guard", "noop"):
                with self.subTest(method=method, effect=effect), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "book.sqlite"
                    with closing(OfflineReservations(path, session_id=SESSION)) as book:
                        account = PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                                               INITIAL_EQUITY, D("0"), SESSION)
                        book.reserve_buy("buy", account, BuyProposal(
                            "SPY", D("100"), D("100"), D("99")), reconciled=True)
                        book.record_hypothetical_fill("buy", "fill", 100, D("100"))
                        token = book.begin_reconciliation()
                        before = book.snapshot()
                        guard = book._guard_state()
                        self.assertEqual(book._meta("halted"), "0")
                        statements = {
                            "cash": "UPDATE book_meta SET value='90001' WHERE key='cash'",
                            "guard": "UPDATE reconciliation_guard SET state='CLEAR',token=NULL WHERE id=1",
                            "noop": "UPDATE book_meta SET value=value WHERE key='cash'",
                        }
                        book._db.execute(
                            "CREATE TEMP TRIGGER extra_halt_write AFTER UPDATE OF value ON main.book_meta "
                            "WHEN NEW.key='halted' AND NEW.value='1' BEGIN "
                            + statements[effect] + "; END")
                        def invoke():
                            if method == "manual":
                                return book.halt()
                            if method == "account":
                                return book.observe_daily_loss(PaperAccount(
                                    D("98000"), INITIAL_EQUITY, D("90000"),
                                    D("-2000"), SESSION), reconciled=True)
                            return observe_offline_portfolio_mark(
                                book, (SourceQuote("SPY", D("80"), D("80.10"), NOW, True),),
                                as_of=NOW, reconciled=True, session_verified=True)
                        with self.assertRaisesRegex(ValueError, "HALT_POSTCONDITION_FAILED"):
                            invoke()
                        self.assertEqual(book.snapshot(), before)
                        self.assertEqual(book._guard_state(), guard)
                        self.assertEqual(book._meta("halted"), "0")
                        book._db.execute("DROP TRIGGER temp.extra_halt_write")
                        invoke()
                        self.assertEqual(book._meta("halted"), "1")
                        self.assertEqual(book._guard_state(), ("CHECKING", token))
                        self.assertEqual(book.snapshot().cash, before.cash)
                    with closing(OfflineReservations(path, session_id=SESSION,
                                                    storage_mode="reopen")) as reopened:
                        self.assertEqual(reopened._meta("halted"), "1")
                        self.assertEqual(reopened._guard_state(), ("CHECKING", token))
                        self.assertEqual(reopened.snapshot().cash, before.cash)
                        self.assertEqual(reopened.snapshot().positions, before.positions)


if __name__ == "__main__":
    unittest.main()
