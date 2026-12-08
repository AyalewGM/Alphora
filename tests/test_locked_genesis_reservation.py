"""Restricted flat-genesis book/ledger coupling on one local connection.

This is an integration fixture, not operational admission or dispatch.
"""
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class LockedGenesisReservationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "shared.db"
        self.session = "2026-12-06"
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        self.ledger.close()
        # Fixture only: both components use the same exclusively owned
        # connection. Runtime construction/ownership is not changed.
        self.ledger._db = self.book._db
        self.oid = "a" * 64
        self.account = PaperAccount(D("100000"), D("100000"), D("100000"),
                                    D(0), self.session)
        self.proposal = BuyProposal("SPY", D(100), D(50), D(48))
        self.now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)

    def owner(self):
        return _scoped_financial_write(
            self.book._db,
            {"book": self.book._transaction_rows,
             "ledger": self.ledger._transaction_rows},
            {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                      "hypothetical_sells", "reconciliation_guard"),
             "ledger": ("orders", "order_events", "order_fills", "ledger_meta")},
        )

    def reserve(self, tx, fee=D("1")):
        return tx.apply("book", self.book._reserve_genesis_buy_locked,
                        self.oid, self.account, self.proposal,
                        fee_budget=fee, reconciled=True)

    def create(self, tx):
        return tx.apply("ledger", self.ledger._create_locked, self.oid,
                        symbol="SPY", side="BUY", qty=100,
                        limit_price=D(50), stop_price=D(48), now=self.now)

    def test_exact_retry_and_cold_reopen_preserve_both_components(self):
        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._reserve_genesis_buy_locked(
                self.oid, self.account, self.proposal, reconciled=True)
        with self.owner() as tx:
            snapshot = self.reserve(tx)
            order = self.create(tx)
            self.assertEqual(snapshot.cash, D("100000"))
            self.assertEqual(snapshot.reserved_cash, D("5001"))
            self.assertEqual(snapshot.available_cash, D("94999"))
            self.assertEqual(order.status, "CREATED")
            before = tx.check(self.book._transaction_rows)
            self.assertEqual(self.reserve(tx), snapshot)
            self.assertEqual(self.create(tx), order)
            self.assertEqual(tx.check(self.book._transaction_rows), before)
        reopened_book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(reopened_book.close)
        reopened_ledger = OrderLedger(self.path, session_id=self.session)
        self.addCleanup(reopened_ledger.close)
        self.assertEqual(reopened_book.snapshot(), snapshot)
        self.assertEqual(reopened_ledger.get(self.oid), order)

    def test_late_failure_rolls_back_both_real_components(self):
        before = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(RuntimeError, "late fixture failure"):
            with self.owner() as tx:
                self.reserve(tx)
                self.create(tx)
                raise RuntimeError("late fixture failure")
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertIsNone(self.ledger.get(self.oid))

    def test_fee_risk_veto_rolls_back_preceding_order_creation(self):
        before = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(ValueError, "RISK_VETO:TRADE_RISK_EXCEEDED"):
            with self.owner() as tx:
                self.create(tx)
                self.reserve(tx, fee=D("301"))
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.assertIsNone(self.ledger.get(self.oid))

    def test_net_zero_same_table_writes_still_rollback(self):
        before = tuple(self.book._db.iterdump())
        original = self.book._reserve_buy_under_lock

        def extra_writes(*args, **kwargs):
            result = original(*args, **kwargs)
            self.book._db.execute("UPDATE buy_intents SET fee_budget='2' WHERE id=?",
                                  (self.oid,))
            self.book._db.execute("UPDATE buy_intents SET fee_budget='1' WHERE id=?",
                                  (self.oid,))
            return result

        with patch.object(self.book, "_reserve_buy_under_lock", side_effect=extra_writes):
            with self.assertRaisesRegex(ValueError, "BUY_RESERVATION_WRITE_MISMATCH"):
                with self.owner() as tx:
                    self.create(tx)
                    self.reserve(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)

    def test_quarantine_refuses_reservation_and_rolls_back_order(self):
        self.book.begin_reconciliation()
        before = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            with self.owner() as tx:
                self.create(tx)
                self.reserve(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.assertTrue(self.book.snapshot().halted)
        self.assertIsNone(self.ledger.get(self.oid))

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
            self.reserve(tx)
            self.create(tx)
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
        with self.owner() as tx:
            self.reserve(tx)
            self.create(tx)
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
        with self.owner() as tx:
            self.reserve(tx)
            self.create(tx)
        self.book.begin_reconciliation()
        before = tuple(self.book._db.iterdump())
        with self.assertRaisesRegex(ValueError, "CHECKED_BUY_FILL_PRECONDITION"):
            with self.owner() as tx:
                self.fill(tx)
        self.assertEqual(tuple(self.book._db.iterdump()), before)
        self.assertTrue(self.book.snapshot().halted)

    def fund_sell_fixture(self):
        with self.owner() as tx:
            self.reserve(tx)
            self.create(tx)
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
