"""Checkpoint admission pin and final-veto regressions; local synthetic data only."""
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
from alphora._local_buy_admission import _apply_fresh_local_buy_admission_locked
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


def admit(tx, parts):
    book, ledger, venue = parts
    return _apply_fresh_local_buy_admission_locked(
        tx, book, ledger, venue, OID,
        PaperAccount(D(100000), D(100000), D(100000), D(0), SESSION),
        BuyProposal("SPY", D(100), D(50), D(48)),
        fee_budget=D(1), expected_snapshot=tx.check(book._snapshot), now=NOW)


class CheckpointAdmissionPinRegressions(unittest.TestCase):
    def _observe_loss(self, tx, db):
        state = tx.apply(
            "session_checkpoint",
            SessionEquityCheckpoint(db)._observe_in_transaction,
            session_id=SESSION, equity=D("98000"), receipt=MARK,
            expected_revision=0, reconciled=True, marks_verified=True)
        self.assertTrue(state.halted)
        return state

    def _assert_cold_unchanged(self, path, journal, expected_dump):
        with closing(connect(path, journal)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                             (journal.lower(),))
            self.assertEqual(tuple(db.iterdump()), expected_dump)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM main.orders").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM main.buy_intents").fetchone(), (0,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_stale_or_missing_pin_rejects_before_admission(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=OPENING)
                with closing(connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), (journal.lower(),))
                    old = pin(db)
                    parts = components(db)
                    with owner(db, parts, old) as tx:
                        self._observe_loss(tx, db)
                    before = tuple(db.iterdump())
                for supplied in (old, None):
                    with self.subTest(pin="missing" if supplied is None else "stale"):
                        with closing(connect(path, journal)) as db:
                            with self.assertRaises((FinancialTransactionError, ValueError)):
                                with owner(db, components(db), supplied):
                                    self.fail("Unverified pin yielded a financial writer")
                            self.assertFalse(db.in_transaction)
                        self._assert_cold_unchanged(path, journal, before)

    def test_partial_checkpoint_catalog_cannot_yield_legacy_writer(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=OPENING)
                with closing(connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), (journal.lower(),))
                    old = pin(db)
                    # Synthetic catalog corruption, outside the financial owner.
                    db.execute("DROP TABLE main.session_equity_halt_events")
                    before = tuple(db.iterdump())
                for supplied in (old, None):
                    with self.subTest(pin="missing" if supplied is None else "pinned"):
                        with closing(connect(path, journal)) as db:
                            with self.assertRaises((FinancialTransactionError, ValueError)):
                                with owner(db, components(db), supplied):
                                    self.fail("Partial checkpoint catalog yielded a writer")
                            self.assertFalse(db.in_transaction)
                        self._assert_cold_unchanged(path, journal, before)

    def test_late_checkpoint_loss_rejects_provisional_admission_commit(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=OPENING)
                with closing(connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), (journal.lower(),))
                    old = pin(db)
                    parts = components(db)
                    before = tuple(db.iterdump())
                    reached_final = False
                    with self.assertRaises((FinancialTransactionError, ValueError)):
                        with owner(db, parts, old) as tx:
                            created, book = admit(tx, parts)
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(book.reserved_cash, D(5001))
                            self._observe_loss(tx, db)
                            reached_final = True
                    self.assertTrue(reached_final, "Did not exercise final commit veto")
                    self.assertFalse(db.in_transaction)
                self._assert_cold_unchanged(path, journal, before)
                # The synthetic late observation rolled back too; this is NOT
                # durable LOSS publication. Operational owner must record loss
                # independently before any subsequent exposure attempt.
                with closing(connect(path, journal)) as db:
                    self.assertEqual(pin(db), old)
