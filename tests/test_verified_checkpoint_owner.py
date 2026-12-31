"""Checkpoint-bearing settled owner composition; synthetic, no OMS authority."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import (
    _catalog, _financial_state_commitment_locked, _verified_settled_financial_write,
)
from alphora._financial_operation_receipt import _append_receipt_locked
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _StagedCommitFence, _prearm_operation, _stage_expected,
)
from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.session_equity import SessionEquityCheckpoint


SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))
OPENING = "a" * 64
MARK = "b" * 64


def _pin(db):
    checkpoint = SessionEquityCheckpoint(db)
    db.execute("BEGIN")
    try:
        return checkpoint._snapshot_in_transaction(), checkpoint._immutable_history()
    finally:
        db.execute("ROLLBACK")


def _owner(db, pin=None):
    return _verified_settled_financial_write(
        db, {"catalog": lambda: _catalog(db)}, {"catalog": ()},
        session_id=SESSION, venue_config=CONFIG, settled_policy_revision="r1",
        checkpoint_pin=pin)


def _observe(tx, checkpoint):
    return tx.apply(
        "session_checkpoint", checkpoint._observe_in_transaction,
        session_id=SESSION, equity=D("98000"), receipt=MARK,
        expected_revision=0, reconciled=True, marks_verified=True)


class VerifiedCheckpointOwnerTests(unittest.TestCase):
    def _create(self, directory):
        path = Path(directory) / "financial.db"
        _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                checkpoint_opening_receipt=OPENING)
        return path

    def _connect(self, path, journal):
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def test_checkpoint_pin_selects_catalog_and_observation_commits(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                path = self._create(directory)
                with closing(self._connect(path, journal)) as db:
                    old = _pin(db)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                        with _owner(db):
                            self.fail("legacy catalog cannot admit checkpoint")
                    with _owner(db, old) as tx:
                        current = _observe(tx, SessionEquityCheckpoint(db))
                        self.assertTrue(db.in_transaction)
                        self.assertTrue(current.halted)
                        self.assertEqual(current.revision, 1)
                        with closing(sqlite3.connect(path, timeout=0,
                                                     isolation_level=None)) as other:
                            with self.assertRaises(sqlite3.OperationalError):
                                other.execute("BEGIN IMMEDIATE")
                    self.assertFalse(db.in_transaction)
                with closing(self._connect(path, journal)) as db:
                    new = _pin(db)
                    self.assertEqual(new[0], current)
                    self.assertEqual(new[1][1][0][1], MARK)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_CHECKPOINT_PIN_MISMATCH"):
                        with _owner(db, old):
                            self.fail("stale pin cannot yield")
                    with _owner(db, new):
                        self.assertTrue(db.in_transaction)
                    self.assertEqual(_pin(db), new)

    def test_reserved_sell_tokens_require_typed_owner_before_receipt_or_consumption(self):
        # A synthetic reference successor containing only a receipt is not
        # an executed settlement or a reserved SELL. Even a valid staged
        # commitment must not allow the generic owner to claim those tokens.
        for journal in ("DELETE", "WAL"):
            for capacity in (False, True):
                for operation, reason in (
                        ("settle", "FINANCIAL_TYPED_SETTLEMENT_REQUIRED"),
                        ("settle-sell", "FINANCIAL_TYPED_SETTLEMENT_REQUIRED"),
                        ("admit-sell", "FINANCIAL_TYPED_SELL_ADMISSION_REQUIRED")):
                    with (self.subTest(journal=journal, capacity=capacity, operation=operation),
                          tempfile.TemporaryDirectory() as directory):
                        path = Path(directory) / "financial.db"
                        registry = Path(directory) / "registry.db"
                        authority = Path(directory) / "authority.db"
                        _create_financial_store(
                            path, session_id=SESSION, venue_config=CONFIG,
                            checkpoint_opening_receipt=OPENING, receipt_bearing=True,
                            capacity_bearing=capacity)
                        with closing(sqlite3.connect(authority)) as adb:
                            adb.execute(_REGISTERED_DDL)
                            adb.execute("INSERT INTO veto_prepare_v2 VALUES "
                                        "(1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                            adb.commit()
                        with closing(self._connect(path, journal)) as db:
                            pin = _pin(db)
                            catalog = _catalog(db)
                            identity = dict(portfolio="portfolio", authority="authority",
                                            epoch="epoch", revision=0, operation=operation)
                            db.execute("BEGIN IMMEDIATE")
                            prior = _financial_state_commitment_locked(db, catalog)
                            request_digest = "c" * 64
                            _append_receipt_locked(db, catalog, **identity, prior=prior,
                                                   request_digest=request_digest)
                            expected = _financial_state_commitment_locked(db, catalog)
                            db.execute("ROLLBACK")
                            before = tuple(db.iterdump())
                            op = dict(identity, prior=prior, store=path)
                            stat = path.stat()
                            with closing(sqlite3.connect(registry)) as rdb:
                                rdb.execute(_OPERATION_DDL)
                                rdb.execute("INSERT INTO veto_registry_v3 VALUES "
                                            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                            (1, "portfolio", "authority", str(authority),
                                             "epoch", None, str(path), stat.st_dev,
                                             stat.st_ino, 0, prior, None, None, 0))
                                rdb.commit()
                            _prearm_operation(registry, **op)
                            staged = _stage_expected(registry, **op, expected=expected)
                            fence = _StagedCommitFence(
                                registry, **op, expected=expected, expected_catalog=catalog,
                                trusted_request_digest=request_digest)
                            with self.assertRaisesRegex(ValueError, reason):
                                with _verified_settled_financial_write(
                                        db, {"catalog": lambda: _catalog(db)}, {"catalog": ()},
                                        session_id=SESSION, venue_config=CONFIG,
                                        settled_policy_revision="r1", checkpoint_pin=pin,
                                        commit_fence=fence,
                                        capacity_admission_pins=((), ()) if capacity else None):
                                    self.fail("reserved token reached generic owner callback")
                            self.assertFalse(db.in_transaction)
                            self.assertFalse(fence._used)
                            self.assertEqual(tuple(db.iterdump()), before)
                        with closing(sqlite3.connect(registry)) as rdb:
                            self.assertEqual(rdb.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), staged)
                        with closing(self._connect(path, journal)) as cold:
                            self.assertEqual(tuple(cold.iterdump()), before)
                            self.assertEqual(cold.execute(
                                "PRAGMA integrity_check").fetchone(), ("ok",))

    def test_checkpoint_and_other_components_share_rollback(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                path = self._create(directory)
                with closing(self._connect(path, journal)) as db:
                    old = _pin(db)
                    before = tuple(db.iterdump())
                    with self.assertRaisesRegex(RuntimeError, "injected owner failure"):
                        with _owner(db, old) as tx:
                            _observe(tx, SessionEquityCheckpoint(db))
                            raise RuntimeError("injected owner failure")
                    self.assertFalse(db.in_transaction)
                with closing(self._connect(path, journal)) as db:
                    self.assertEqual(_pin(db), old)
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_same_state_but_wrong_history_pin_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._create(directory)
            with closing(self._connect(path, "WAL")) as db:
                old = _pin(db)
                before = tuple(db.iterdump())
                wrong = (old[0], ((), *old[1][1:]))
                with self.assertRaisesRegex(ValueError, "FINANCIAL_CHECKPOINT_PIN_MISMATCH"):
                    with _owner(db, wrong):
                        self.fail("history mismatch cannot yield")
                self.assertEqual(tuple(db.iterdump()), before)
