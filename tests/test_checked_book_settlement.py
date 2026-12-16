"""Scoped checked book settlement only; no operational admission or dispatch."""
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class CheckedBookSettlementTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "book.db"
        self.session = "2026-12-06"
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.oid = "a" * 64
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), self.session)
        proposal = BuyProposal("SPY", D(100), D(50), D(48))
        self.book.reserve_buy(self.oid, account, proposal,
                              fee_budget=D("1"), reconciled=True)

    def owner(self):
        return _scoped_financial_write(
            self.book._db, {"book": self.book._transaction_rows},
            {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                      "hypothetical_sells", "reconciliation_guard")})

    def fill(self, tx, fill_id="fill1", qty=40, price=D(49), fee=D("0.40")):
        return tx.apply("book", self.book._record_checked_buy_fill_locked,
                        self.oid, fill_id, qty, price, fee=fee,
                        expected_order=("SPY", 100, D(50), D(48)))

    def test_checked_buy_fill_partial_full_retry_and_reopen(self):
        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._record_checked_buy_fill_locked(
                self.oid, "fill1", 40, D(49), fee=D("0.40"),
                expected_order=("SPY", 100, D(50), D(48)))
        with self.owner() as tx:
            partial = self.fill(tx)
            self.assertEqual(partial.cash, D("98039.60"))
            self.assertEqual(partial.reserved_cash, D("3000.60"))
            before = tx.check(self.book._transaction_rows)
            self.assertEqual(self.fill(tx, price=D("49.0"), fee=D("0.4")),
                             partial)
            self.assertEqual(tx.check(self.book._transaction_rows), before)
            full = self.fill(tx, "fill2", 60, D(50), D("0.60"))
            self.assertEqual(full.cash, D("95039"))
            self.assertEqual(full.reserved_cash, D(0))
        reopened = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot(), full)

    def test_checked_fill_caught_write_mismatch_poison_and_rollback(self):
        before = tuple(self.book._db.iterdump())
        original = self.book._record_buy_fill_locked

        def extra_writes(*args, **kwargs):
            result = original(*args, **kwargs)
            self.book._db.execute(
                "UPDATE book_meta SET value=value WHERE key='cash'")
            return result

        with patch.object(self.book, "_record_buy_fill_locked",
                          side_effect=extra_writes):
            with self.assertRaisesRegex(FinancialTransactionError,
                                        "FINANCIAL_TRANSACTION_UNUSABLE"):
                with self.owner() as tx:
                    with self.assertRaisesRegex(ValueError,
                                                "BUY_FILL_WRITE_MISMATCH"):
                        self.fill(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        with self.owner() as tx:
            self.assertEqual(self.fill(tx).cash, D("98039.60"))

    def test_checked_fill_rejects_quarantine_and_preserves_reservation(self):
        self.book.begin_reconciliation()
        before = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(ValueError, "CHECKED_BUY_FILL_PRECONDITION"):
            with self.owner() as tx:
                self.fill(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.assertTrue(self.book.snapshot().halted)

    def fund_sell_fixture(self):
        with self.owner() as tx:
            self.fill(tx)
            return self.fill(tx, "fill2", 60, D(50), D("0.60"))

    def sell(self, tx, fill_id="sell1", qty=40, price=D(55), fee=D("0.40")):
        return tx.apply("book", self.book._record_checked_sell_fill_locked,
                        fill_id, "SPY", qty, price, fee=fee)

    def test_checked_sell_partial_full_retry_and_reopen(self):
        self.fund_sell_fixture()
        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._record_checked_sell_fill_locked(
                "sell1", "SPY", 40, D(55), fee=D("0.40"))
        with self.owner() as tx:
            partial = self.sell(tx)
            self.assertEqual(partial.cash, D("97238.60"))
            self.assertEqual(partial.positions, (("SPY", 60, D("2976.60")),))
            self.assertEqual(partial.realized_pnl, D("215.20"))
            before = tx.check(self.book._transaction_rows)
            self.assertEqual(self.sell(tx, price=D("55.0"), fee=D("0.4")),
                             partial)
            self.assertEqual(tx.check(self.book._transaction_rows), before)
            full = self.sell(tx, "sell2", 60, D(52), D("0.60"))
            self.assertEqual(full.cash, D("100358"))
            self.assertEqual(full.positions, ())
            self.assertEqual(full.realized_pnl, D("358"))
        reopened = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot(), full)

    def test_checked_sell_caught_write_mismatch_poison_and_rollback(self):
        self.fund_sell_fixture()
        before = tuple(self.book._db.iterdump())
        original = self.book._record_sell_fill_locked

        def extra_writes(*args, **kwargs):
            result = original(*args, **kwargs)
            self.book._db.execute(
                "UPDATE book_meta SET value=value WHERE key='cash'")
            return result

        with patch.object(self.book, "_record_sell_fill_locked",
                          side_effect=extra_writes):
            with self.assertRaisesRegex(FinancialTransactionError,
                                        "FINANCIAL_TRANSACTION_UNUSABLE"):
                with self.owner() as tx:
                    with self.assertRaisesRegex(ValueError,
                                                "SELL_FILL_WRITE_MISMATCH"):
                        self.sell(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        with self.owner() as tx:
            self.assertEqual(self.sell(tx).cash, D("97238.60"))

    def test_checked_sell_rejects_conflict_oversell_and_quarantine(self):
        self.fund_sell_fixture()
        with self.owner() as tx:
            self.sell(tx)
        before = tuple(self.book._db.iterdump())
        for error, args in (("CONFLICTING_SELL_FILL_ID", ("sell1", 41)),
                            ("SYNTHETIC_OVERSELL", ("sell2", 61))):
            with self.assertRaisesRegex(ValueError, error):
                with self.owner() as tx:
                    self.sell(tx, *args)
            self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.book.begin_reconciliation()
        guarded = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(ValueError, "CHECKED_SELL_FILL_PRECONDITION"):
            with self.owner() as tx:
                self.sell(tx, "sell2", 60)
        self.assertEqual(tuple(self.book._db.iterdump()), guarded)
        self.assertTrue(self.book.snapshot().halted)
