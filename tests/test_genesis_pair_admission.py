"""Restricted atomic genesis pair admission; no venue or runtime activation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_transaction import FinancialTransactionError
from alphora._genesis_admission import _GenesisBuyIntent, _admit_genesis_pair_fixture
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class GenesisPairAdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pair.db"
        self.session = "2026-12-06"
        self.book, self.ledger = self.handles()
        self.addCleanup(self.book.close)
        self.intent = _GenesisBuyIntent("a" * 64, self.session,
            self.book._policy.fingerprint(), "SPY", 100, D(50), D(48), D(1))
        self.now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)

    def handles(self):
        book = OfflineReservations(self.path, session_id=self.session)
        ledger = OrderLedger(self.path, session_id=self.session)
        ledger.close()
        ledger._db = book._db
        return book, ledger

    def admit(self, intent=None, book=None, ledger=None):
        book = book or self.book
        ledger = ledger or self.ledger
        return _admit_genesis_pair_fixture(book._db, book, ledger,
                                          intent or self.intent, now=self.now)

    def dump(self):
        return tuple(self.book._db.iterdump())

    def reserve_only(self):
        self.book.reserve_buy(self.intent.order_id,
            PaperAccount(D(100000), D(100000), D(100000), D(0), self.session),
            BuyProposal("SPY", D(100), D(50), D(48)),
            fee_budget=D(1), reconciled=True)

    def order_only(self, **changes):
        fields = dict(symbol="SPY", side="BUY", qty=100, limit_price=D(50),
                      stop_price=D(48), now=self.now)
        fields.update(changes)
        return self.ledger.create(self.intent.order_id, **fields)

    def test_exact_retry_and_cold_reopen(self):
        state, order = self.admit()
        self.assertEqual(state.reserved_cash, D(5001))
        self.assertEqual(state.available_cash, D(94999))
        self.assertEqual(order.status, "CREATED")
        before = self.dump()
        self.assertEqual(self.admit(), (state, order))
        self.assertEqual(self.dump(), before)
        book, ledger = self.handles()
        try:
            self.assertEqual(self.admit(book=book, ledger=ledger), (state, order))
        finally:
            book.close()
        self.assertEqual(self.dump(), before)
        for field, value in (("fee_budget", D(2)), ("qty", 99),
                             ("symbol", "QQQ"), ("price", D(51)),
                             ("stop", D(47)), ("session_id", "other"),
                             ("policy_digest", "bad")):
            with self.subTest(field=field):
                with self.assertRaises(FinancialTransactionError):
                    self.admit(replace(self.intent, **{field: value}))
                self.assertEqual(self.dump(), before)

    def test_orphan_book_is_not_adopted_after_restart(self):
        self.reserve_only()
        before = self.dump()
        book, ledger = self.handles()
        try:
            with self.assertRaises(FinancialTransactionError):
                self.admit(book=book, ledger=ledger)
        finally:
            book.close()
        self.assertEqual(self.dump(), before)

    def test_orphan_ledger_is_not_adopted(self):
        self.order_only()
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)

    def test_same_id_mismatched_components_are_not_adopted(self):
        self.reserve_only()
        self.order_only(qty=101)
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)

    def test_wrong_ledger_callback_rolls_back_both_components(self):
        before = self.dump()
        original = self.ledger._create_locked
        def wrong(*args, **kwargs):
            kwargs["qty"] = 101
            return original(*args, **kwargs)
        with patch.object(self.ledger, "_create_locked", side_effect=wrong):
            with self.assertRaises(FinancialTransactionError):
                self.admit()
        self.assertEqual(self.dump(), before)

    def test_competing_distinct_intents_only_one_pair_commits(self):
        barrier = Barrier(2)
        def attempt(intent):
            book, ledger = self.handles()
            try:
                barrier.wait(timeout=10)
                try:
                    return self.admit(intent, book, ledger)[1].client_order_id
                except FinancialTransactionError:
                    return None
            finally:
                book.close()
        other = replace(self.intent, order_id="b" * 64, symbol="QQQ")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.intent, other)))
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual([o.client_order_id for o in self.ledger.orders()], winners)

    def test_checkpoint_and_quarantine_are_not_admission_authority(self):
        self.book._db.execute("CREATE TABLE session_equity_unknown (id INTEGER)")
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)
        self.book._db.execute("DROP TABLE session_equity_unknown")
        self.book.begin_reconciliation()
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)

    def test_tampered_fee_even_with_matching_caller_rejected_after_restart(self):
        self.admit()
        for fee in (D(2), D(301)):
            with self.subTest(fee=fee):
                self.book._db.execute("UPDATE buy_intents SET fee_budget=?", (str(fee),))
                before = self.dump()
                book, ledger = self.handles()
                try:
                    with self.assertRaises(FinancialTransactionError):
                        self.admit(replace(self.intent, fee_budget=fee), book, ledger)
                finally:
                    book.close()
                self.assertEqual(self.dump(), before)
        self.book._db.execute("UPDATE buy_intents SET fee_budget='1'")
        self.assertEqual(self.admit()[0].reserved_cash, D(5001))

    def test_open_handles_reject_persisted_policy_change_on_retry(self):
        self.admit()
        self.book._db.execute(
            "UPDATE book_meta SET value='0.004|0.1' WHERE key='risk_policy'")
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)
        self.book._db.execute("UPDATE book_meta SET value=? WHERE key='risk_policy'",
                              (self.intent.policy_digest,))
        self.assertEqual(self.admit()[0].reserved_cash, D(5001))

    def test_matching_legacy_pair_without_creation_witness_rejected(self):
        self.reserve_only()
        self.order_only()
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            self.admit()
        self.assertEqual(self.dump(), before)
