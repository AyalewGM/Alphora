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
from alphora.risk import BuyProposal, INITIAL_EQUITY, PaperAccount, RiskPolicy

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


    def test_exact_fallback_rejects_policy_drift_and_preserves_tighter_loss(self):
        # Exercise the real fractional-cent settlement and both valuation
        # branches; the fallback must not use an unverified looser policy.
        for journal in ("DELETE", "WAL"):
            for drift in ("runtime", "persisted"):
                with self.subTest(journal=journal, drift=drift), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "book.sqlite"
                    policy = RiskPolicy(daily_loss_fraction=D("0.01"))
                    book = OfflineReservations(path, session_id=SESSION, policy=policy)
                    try:
                        self.assertEqual(book._db.execute(
                            "PRAGMA journal_mode=" + journal).fetchone(), (journal.lower(),))
                        book.reserve_buy(
                            "legacy-buy",
                            PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                                         INITIAL_EQUITY, D(0), SESSION),
                            BuyProposal("SPY", D(100), D(50), D(48)),
                            fee_budget=D(1), reconciled=True)
                        book.record_hypothetical_fill(
                            "legacy-buy", "legacy-fill", 100, D(49), fee=D("0.005"))
                        before = book.snapshot()
                        self.assertEqual(before.cash, D("95099.995"))
                        self.assertFalse(before.pending)

                        def observe(bid, *, at=NOW):
                            return observe_offline_portfolio_mark(
                                book, (SourceQuote("SPY", D(bid), D(bid), at, True),),
                                as_of=NOW, reconciled=True, session_verified=True)

                        if drift == "runtime":
                            object.__setattr__(book._policy, "daily_loss_fraction", D("0.02"))
                        else:
                            book._db.execute(
                                "UPDATE book_meta SET value=? WHERE key='risk_policy'",
                                (RiskPolicy().fingerprint(),))
                        with self.assertRaisesRegex(ValueError, "^BOOK_POLICY_UNVERIFIED$"):
                            observe("39")
                        self.assertFalse(book._db.in_transaction)
                        self.assertEqual(book.snapshot(), before)
                        self.assertEqual(book._meta("halted"), "0")

                        if drift == "runtime":
                            object.__setattr__(book._policy, "daily_loss_fraction", D("0.01"))
                        else:
                            book._db.execute(
                                "UPDATE book_meta SET value=? WHERE key='risk_policy'",
                                (policy.fingerprint(),))
                        # Exact marks: 99000.995 is safe; 98999.995 breaches.
                        # Neither may return a cent-cash admission account.
                        for invalid in (observe("39", at=NOW-timedelta(seconds=6)),
                                        observe("39.01")):
                            self.assertFalse(invalid.valid)
                            self.assertIsNone(invalid.mark)
                            self.assertIsNone(invalid.book)
                            self.assertEqual(book._meta("halted"), "0")
                            self.assertEqual(book.snapshot(), before)
                        loss = observe("39")
                        self.assertFalse(loss.valid)
                        self.assertEqual(loss.reason, "DAILY_LOSS_HALT_REQUIRED")
                        self.assertIsNone(loss.mark)
                        self.assertIsNone(loss.book)
                        self.assertEqual(book._meta("halted"), "1")
                        after = book.snapshot()
                        self.assertTrue(after.halted)
                        self.assertEqual(after.cash, before.cash)
                        self.assertEqual(after.positions, before.positions)
                        self.assertEqual(after.pending, before.pending)
                    finally:
                        book.close()
                    reopened = OfflineReservations(path, session_id=SESSION, policy=policy)
                    try:
                        self.assertEqual(reopened.snapshot(), after)
                        self.assertEqual(reopened._meta("halted"), "1")
                        recovery = observe_offline_portfolio_mark(
                            reopened, (SourceQuote("SPY", D("51"), D("51"), NOW, True),),
                            as_of=NOW, reconciled=True, session_verified=True)
                        self.assertFalse(recovery.valid)
                        self.assertIsNone(recovery.mark)
                        self.assertIsNone(recovery.book)
                        self.assertEqual(reopened.snapshot(), after)
                    finally:
                        reopened.close()


if __name__ == "__main__":
    unittest.main()
