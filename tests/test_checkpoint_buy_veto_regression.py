"""Failing-before diagnostic: checkpoint LOSS must veto fresh local BUY.

Synthetic caller assertions, no dispatch or broker. This tests component
composition, not a replacement for authenticated operational admission.
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _verified_settled_financial_write
from alphora._financial_transaction import FinancialTransactionError
from alphora._local_buy_admission import (
    _apply_fresh_local_buy_admission_locked, _require_checkpoint_buy_veto,
)
from alphora._local_full_buy import _local_settlement_scope
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.broker._local_venue_lifecycle import _LocalVenueLifecycle
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount, DEFAULT_RISK_POLICY
from alphora.session_equity import SessionEquityCheckpoint

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))
OPENING = "a" * 64
MARK = "b" * 64
OID = "c" * 64
NOW = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)


class RollBackControl(Exception):
    pass


def connect(path, journal):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA journal_mode=" + journal)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA recursive_triggers=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def pin(db):
    checkpoint = SessionEquityCheckpoint(db)
    db.execute("BEGIN")
    try:
        return checkpoint._snapshot_in_transaction(), checkpoint._immutable_history()
    finally:
        db.execute("ROLLBACK")


def components(db):
    book = OfflineReservations.__new__(OfflineReservations)
    book._db = db
    book._policy = DEFAULT_RISK_POLICY
    book._dispatch_fence_active = False
    ledger = OrderLedger.__new__(OrderLedger)
    ledger._db = db
    ledger._session = SESSION
    return book, ledger, _LocalVenueLifecycle(db)


def owner(db, parts, checkpoint_pin):
    reads, tables = _local_settlement_scope(*parts)
    return _verified_settled_financial_write(
        db, reads, tables, session_id=SESSION, venue_config=CONFIG,
        settled_policy_revision="r1", checkpoint_pin=checkpoint_pin)


def admit(tx, parts, *, account=None):
    book, ledger, venue = parts
    return _apply_fresh_local_buy_admission_locked(
        tx, book, ledger, venue, OID,
        account if account is not None else
        PaperAccount(D(100000), D(100000), D(100000), D(0), SESSION),
        BuyProposal("SPY", D(100), D(50), D(48)),
        fee_budget=D(1), expected_snapshot=tx.check(book._snapshot), now=NOW)


class CheckpointBuyVetoRegression(unittest.TestCase):
    def test_checkpoint_loss_survives_cold_restart_and_denies_fresh_hold(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=OPENING)
                with closing(connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    old = pin(db)
                    parts = components(db)
                    # Positive control: identical fixture allows provisional
                    # CREATED before the synthetic loss, then rolls it back.
                    with self.assertRaises(RollBackControl):
                        with owner(db, parts, old) as tx:
                            created, book = admit(tx, parts)
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(book.reserved_cash, D(5001))
                            raise RollBackControl()
                    self.assertEqual(pin(db), old)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM main.orders").fetchone(), (0,))
                    with owner(db, parts, old) as tx:
                        current = tx.apply(
                            "session_checkpoint",
                            SessionEquityCheckpoint(db)._observe_in_transaction,
                            session_id=SESSION, equity=D("98000"), receipt=MARK,
                            expected_revision=0, reconciled=True, marks_verified=True)
                        self.assertTrue(current.halted)
                with closing(connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    halted_pin = pin(db)
                    self.assertEqual(halted_pin[0], current)
                    self.assertEqual(db.execute(
                        "SELECT value FROM main.book_meta WHERE key='halted'").fetchone(), ("0",))
                    parts = components(db)
                    before = tuple(db.iterdump())
                    rejected = False
                    try:
                        with owner(db, parts, halted_pin) as tx:
                            admit(tx, parts)
                    except (FinancialTransactionError, ValueError):
                        rejected = True
                # Verify durable outcomes even if the admission was accepted.
                with closing(connect(path, journal)) as db:
                    self.assertEqual(pin(db), halted_pin)
                    with self.subTest(invariant="no durable exposure"):
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM main.orders").fetchone(), (0,))
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM main.buy_intents").fetchone(), (0,))
                        self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertTrue(rejected, "CHECKPOINT_BUY_VETO_MISSING")

    def test_clear_checkpoint_rejects_different_account_mark(self):
        # A verified-looking CLEAR flag is insufficient if the admission
        # account presents a different valuation. Keep both the checkpoint
        # and all financial rows unchanged on rejection.
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=OPENING)
                with closing(connect(path, journal)) as db:
                    parts = components(db)
                    original = pin(db)
                    with owner(db, parts, original) as tx:
                        current = tx.apply(
                            "session_checkpoint",
                            SessionEquityCheckpoint(db)._observe_in_transaction,
                            session_id=SESSION, equity=D("99000"), receipt=MARK,
                            expected_revision=0, reconciled=True, marks_verified=True)
                        self.assertFalse(current.halted)
                with closing(connect(path, journal)) as db:
                    current_pin = pin(db)
                    self.assertEqual(current_pin[0], current)
                    parts = components(db)
                    before = tuple(db.iterdump())
                    with self.assertRaisesRegex(
                            FinancialTransactionError, "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
                        with owner(db, parts, current_pin) as tx:
                            admit(tx, parts)  # deliberately stale $100k assertion
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(pin(db), current_pin)
                    # Discriminate the checkpoint comparison from the
                    # independent cash-only accounting invariant. A matching
                    # $99k mark can pass the veto, but this $100k cash-only
                    # fixture cannot legitimately admit a $99k account.
                    matching = PaperAccount(
                        D(99000), D(100000), D(100000), D(-1000), SESSION)
                    with owner(db, parts, current_pin) as tx:
                        tx.check(_require_checkpoint_buy_veto, tx, db, SESSION,
                                 account=matching)
                    self.assertEqual(tuple(db.iterdump()), before)
                    with self.assertRaisesRegex(
                            ValueError, "RISK_VETO:UNBACKED_ACCOUNT_EQUITY"):
                        with owner(db, parts, current_pin) as tx:
                            admit(tx, parts, account=matching)
                    self.assertEqual(tuple(db.iterdump()), before)
                    # Keep current equity fixed and alter only the opening
                    # baseline and its corresponding reported P&L.
                    wrong_opening = PaperAccount(
                        D(99000), D(101000), D(100000), D(-2000), SESSION)
                    with self.assertRaisesRegex(
                            FinancialTransactionError, "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
                        with owner(db, parts, current_pin) as tx:
                            admit(tx, parts, account=wrong_opening)
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(pin(db), current_pin)
                    # A subsequent consistent synthetic mark restores the
                    # matching-account positive control without erasing history.
                    with owner(db, parts, current_pin) as tx:
                        recovered = tx.apply(
                            "session_checkpoint",
                            SessionEquityCheckpoint(db)._observe_in_transaction,
                            session_id=SESSION, equity=D("100000"), receipt="d" * 64,
                            expected_revision=current.revision,
                            reconciled=True, marks_verified=True)
                        self.assertFalse(recovered.halted)
                    recovered_pin = pin(db)
                    self.assertEqual(recovered_pin[0].observations, 2)
                    with self.assertRaises(RollBackControl):
                        with owner(db, parts, recovered_pin) as tx:
                            created, book = admit(tx, parts)
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(book.reserved_cash, D(5001))
                            raise RollBackControl()
                    self.assertEqual(pin(db), recovered_pin)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM main.orders").fetchone(), (0,))
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM main.buy_intents").fetchone(), (0,))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
