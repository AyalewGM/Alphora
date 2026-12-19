"""Checkpoint-bearing settled owner composition; synthetic, no OMS authority."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import (
    _catalog, _verified_settled_financial_write,
)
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
