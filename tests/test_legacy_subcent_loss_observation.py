"""Legacy settled fee evidence must not suppress a terminal paper loss halt."""
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from alphora.offline_portfolio_mark import SourceQuote
from alphora.offline_portfolio_observer import observe_offline_portfolio_mark
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, INITIAL_EQUITY, PaperAccount

SESSION = "2026-11-09"
NOW = datetime(2026, 11, 9, 10, tzinfo=ZoneInfo("America/New_York"))


class SubcentLossObservationTests(unittest.TestCase):
    def test_legacy_fee_loss_persists_without_exposing_admission_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=SESSION)
            try:
                book.reserve_buy(
                    "legacy-buy",
                    PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                                 INITIAL_EQUITY, D(0), SESSION),
                    BuyProposal("SPY", D(100), D(50), D(48)),
                    fee_budget=D(1), reconciled=True,
                )
                book.record_hypothetical_fill(
                    "legacy-buy", "legacy-fill", 100, D(49), fee=D("0.005")
                )
                before = book.snapshot()
                self.assertEqual(before.cash, D("95099.995"))
                self.assertFalse(before.pending)

                def observe(bid, *, at=NOW):
                    return observe_offline_portfolio_mark(
                        book, (SourceQuote("SPY", D(bid), D(bid), at, True),),
                        as_of=NOW, reconciled=True, session_verified=True,
                    )

                # A stale breach and a fresh nonbreach cannot set the halt.
                for invalid in (observe("29", at=NOW-timedelta(seconds=6)),
                                observe("29.01")):
                    self.assertFalse(invalid.valid)
                    self.assertIsNone(invalid.mark)
                    self.assertIsNone(invalid.book)
                    self.assertEqual(book._meta("halted"), "0")

                # Exact equity is 97999.995, not a cent-rounded 98000.
                result = observe("29")
                self.assertFalse(result.valid)  # no executable account
                self.assertIsNone(result.mark)
                self.assertIsNone(result.book)
                self.assertEqual(book._meta("halted"), "1")
                self.assertEqual(result.reason, "DAILY_LOSS_HALT_REQUIRED")
                self.assertEqual(book.snapshot().cash, before.cash)
                self.assertEqual(book.snapshot().positions, before.positions)
                # A later fresh recovery cannot clear the durable halt.
                observe("51")
                self.assertEqual(book._meta("halted"), "1")
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id=SESSION)
            try:
                self.assertTrue(reopened.snapshot().halted)
                self.assertEqual(reopened._meta("halted"), "1")
                self.assertEqual(reopened.snapshot().cash, before.cash)
            finally:
                reopened.close()


if __name__ == "__main__":
    unittest.main()
