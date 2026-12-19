"""Restricted common-owner cash hold and CREATED composition, no dispatch.

Caller-asserted synthetic marks only. This is not integrated manager authority.
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._financial_transaction import FinancialTransactionError
from alphora._local_buy_admission import _apply_fresh_local_buy_admission_locked
from alphora._local_full_buy import _local_settlement_scope
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class ScopedCreatedReservationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "common.sqlite"
        self.session = "2026-11-02"
        self.now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        self.ledger.close()
        self.ledger._db = self.book._db
        self.oid = "a" * 64
        self.account = PaperAccount(D(100000), D(100000), D(100000),
                                    D(0), self.session)
        self.proposal = BuyProposal("SPY", D(100), D(50), D(48))
        self.fee = D(1)

    def owner(self):
        return _scoped_financial_write(
            self.book._db,
            {"book": self.book._transaction_rows,
             "ledger": self.ledger._transaction_rows},
            {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                      "hypothetical_sells", "reconciliation_guard"),
             "ledger": ("orders", "order_events", "order_fills", "ledger_meta")})

    def reserve(self, tx, observed):
        return tx.apply("book", self.book._reserve_checked_buy_locked,
                        self.oid, self.account, self.proposal,
                        fee_budget=self.fee, expected_snapshot=observed)

    def create(self, tx, *, symbol="SPY"):
        return tx.apply("ledger", self.ledger._create_locked, self.oid,
                        symbol=symbol, side="BUY", qty=100, limit_price=D(50),
                        stop_price=D(48), now=self.now)

    def rows(self):
        return tuple(self.book._db.iterdump())

    def test_hold_and_created_commit_together_and_replay(self):
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        with self.owner() as tx:
            reserved = self.reserve(tx, observed)
            created = self.create(tx)
            self.assertEqual((reserved.cash, reserved.reserved_cash,
                              reserved.available_cash), (D(100000), D(5001), D(94999)))
            self.assertEqual(created.status, "CREATED")
            observer = sqlite3.connect(self.path)
            try:
                for table in ("buy_intents", "orders", "order_events"):
                    self.assertEqual(observer.execute(
                        f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
            finally:
                observer.close()
        other_book = OfflineReservations(self.path, session_id=self.session)
        other_ledger = OrderLedger(self.path, session_id=self.session)
        try:
            self.assertEqual(other_book.snapshot(), reserved)
            self.assertEqual(other_ledger.get(self.oid), created)
        finally:
            other_ledger.close()
            other_book.close()
        before = self.rows()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        with self.owner() as tx:
            self.assertEqual(self.reserve(tx, observed), reserved)
            self.assertEqual(self.create(tx), created)
        self.assertEqual(self.rows(), before)

    def test_caught_conflicting_created_rolls_back_provisional_hold(self):
        # Pre-existing incompatible ledger identity must not create a hold.
        with self.owner() as tx:
            self.create(tx, symbol="QQQ")
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                self.reserve(tx, observed)
                with self.assertRaisesRegex(ValueError, "CONFLICTING_ORDER_ID"):
                    self.create(tx)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.ledger.get(self.oid).symbol, "QQQ")

    def test_durable_loss_observation_survives_rejected_admission(self):
        loss = PaperAccount(D(98000), D(100000), D(100000),
                            D(-2000), self.session)
        halted = self.book.observe_daily_loss(loss, reconciled=True)
        self.assertTrue(halted.halted)
        before = self.rows()
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            with self.owner() as tx:
                self.reserve(tx, halted)
        self.assertEqual(self.rows(), before)
        reopened = OfflineReservations(self.path, session_id=self.session)
        try:
            self.assertTrue(reopened.snapshot().halted)
            self.assertEqual(reopened.snapshot().reserved_cash, D(0))
        finally:
            reopened.close()
        self.assertIsNone(self.ledger.get(self.oid))

    def test_noncommitting_operations_require_owner(self):
        observed = self.book.snapshot()
        before = self.rows()
        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._reserve_checked_buy_locked(
                self.oid, self.account, self.proposal, fee_budget=self.fee,
                expected_snapshot=observed)
        with self.assertRaisesRegex(RuntimeError, "LEDGER_TRANSACTION_REQUIRED"):
            self.ledger._create_locked(self.oid, symbol="SPY", side="BUY",
                                       qty=100, limit_price=D(50),
                                       stop_price=D(48), now=self.now)
        self.assertEqual(self.rows(), before)

    def admission_venue(self):
        db = self.book._db
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            _install_local_venue_events(db)
            _install_local_venue_lifecycle(db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return _LocalVenueLifecycle(db)

    def admission_owner(self, venue):
        reads, tables = _local_settlement_scope(self.book, self.ledger, venue)
        return _scoped_financial_write(self.book._db, reads, tables)

    def admit(self, tx, venue, observed):
        return _apply_fresh_local_buy_admission_locked(
            tx, self.book, self.ledger, venue, self.oid, self.account,
            self.proposal, fee_budget=self.fee, expected_snapshot=observed,
            now=self.now)

    def test_fresh_admission_commits_pair_and_refuses_blind_replay(self):
        venue = self.admission_venue()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        with self.admission_owner(venue) as tx:
            order, snapshot = self.admit(tx, venue, observed)
            self.assertEqual(order.status, "CREATED")
            self.assertEqual(snapshot.reserved_cash, D(5001))
        self.assertEqual(self.ledger.get(self.oid), order)
        self.assertEqual(self.book.snapshot(), snapshot)
        self.assertEqual(venue.snapshot(), ((), (), ()))
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.admission_owner(venue) as tx:
                self.admit(tx, venue, snapshot)
        self.assertEqual(self.rows(), before)

    def test_fresh_admission_final_pair_rejects_later_book_mutation(self):
        venue = self.admission_venue()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        before = self.rows()
        for column, value in (("symbol", "QQQ"), ("stop_price", "47")):
            with self.subTest(column=column):
                with self.assertRaisesRegex(
                        FinancialTransactionError,
                        "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
                    with self.admission_owner(venue) as tx:
                        self.admit(tx, venue, observed)
                        tx.apply("book", lambda: self.book._db.execute(
                            "UPDATE buy_intents SET " + column + "=? WHERE id=?",
                            (value, self.oid)))
                self.assertEqual(self.rows(), before)
                self.assertIsNone(self.ledger.get(self.oid))
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))

    def test_fresh_admission_rejects_later_prior_hold_mutation(self):
        venue = self.admission_venue()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        prior_id = self.oid
        with self.admission_owner(venue) as tx:
            self.admit(tx, venue, observed)
        prior = self.ledger.get(prior_id)
        self.oid = "b" * 64
        self.proposal = BuyProposal("QQQ", D(100), D(50), D(48))
        observed = self.book.snapshot()
        before = self.rows()
        for restore in (False, True):
            with self.subTest(restore=restore):
                with self.assertRaisesRegex(
                        FinancialTransactionError,
                        "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
                    with self.admission_owner(venue) as tx:
                        self.admit(tx, venue, observed)

                        def mutate_prior():
                            self.book._db.execute(
                                "UPDATE buy_intents SET stop_price=? WHERE id=?",
                                ("40", prior_id))
                            if restore:
                                self.book._db.execute(
                                    "UPDATE buy_intents SET stop_price=? WHERE id=?",
                                    ("48", prior_id))

                        tx.apply("book", mutate_prior)
                self.assertEqual(self.rows(), before)
                self.assertEqual(self.ledger.get(prior_id), prior)
                self.assertIsNone(self.ledger.get(self.oid))
                self.assertEqual(self.book.snapshot(), observed)
        # Legitimate second admission remains possible in a fresh owner.
        with self.admission_owner(venue) as tx:
            order, snapshot = self.admit(tx, venue, observed)
        self.assertEqual(self.ledger.get(self.oid), order)
        self.assertEqual(self.ledger.get(prior_id), prior)
        self.assertEqual(snapshot.reserved_cash, D(10002))

    def test_fresh_admission_refuses_preexisting_mismatched_open_buy(self):
        venue = self.admission_venue()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        prior_id = self.oid
        with self.admission_owner(venue) as tx:
            self.admit(tx, venue, observed)
        # The previous hold is structurally valid but no longer agrees with
        # the immutable ledger intent. Pinning that state is insufficient.
        with self.owner() as tx:
            tx.apply("book", lambda: self.book._db.execute(
                "UPDATE buy_intents SET stop_price=? WHERE id=?",
                ("40", prior_id)))
        self.oid = "b" * 64
        self.proposal = BuyProposal("QQQ", D(100), D(50), D(48))
        observed = self.book.snapshot()
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
            with self.admission_owner(venue) as tx:
                self.admit(tx, venue, observed)
        self.assertEqual(self.rows(), before)
        self.assertIsNone(self.ledger.get(self.oid))
        self.assertEqual(self.ledger.get(prior_id).stop_price, D(48))

    def test_fresh_admission_refuses_preexisting_orphan_open_buy(self):
        venue = self.admission_venue()
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        with self.owner() as tx:
            self.reserve(tx, observed)
        self.oid = "b" * 64
        self.proposal = BuyProposal("QQQ", D(100), D(50), D(48))
        observed = self.book.snapshot()
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
            with self.admission_owner(venue) as tx:
                self.admit(tx, venue, observed)
        self.assertEqual(self.rows(), before)
        self.assertIsNone(self.ledger.get(self.oid))

    def test_fresh_admission_rejects_preexisting_sent_without_hold(self):
        venue = self.admission_venue()
        with self.owner() as tx:
            self.create(tx)
        self.ledger.mark_sent(self.oid, now=self.now)
        observed = self.book.observe_daily_loss(self.account, reconciled=True)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.admission_owner(venue) as tx:
                self.admit(tx, venue, observed)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
