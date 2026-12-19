"""Provisional integrated genesis: no operational enrollment or dispatch."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _preflight_existing_financial_store
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.orders import LedgerIntegrityError
from alphora.session_equity import SessionEquityCheckpoint

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))
RECEIPT = "a" * 64


class IntegratedCheckpointGenesisTests(unittest.TestCase):
    def test_cold_reference_and_explicit_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "financial.db"
            _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                    checkpoint_opening_receipt=RECEIPT)
            with closing(sqlite3.connect(path)) as db:
                state = SessionEquityCheckpoint(db).snapshot()
                self.assertEqual(state.opening_equity, D(100000))
                self.assertEqual(state.opening_receipt, RECEIPT)
                self.assertEqual(state.revision, 0)
                before = tuple(db.iterdump())
            def inspect(receipt=None):
                return _preflight_existing_financial_store(
                    path, session_id=SESSION, venue_config=CONFIG,
                    checkpoint_opening_receipt=receipt)
            self.assertIsNone(inspect(RECEIPT))
            with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                inspect()
            with self.assertRaisesRegex(ValueError, "FINANCIAL_CHECKPOINT_GENESIS_MISMATCH"):
                inspect("b" * 64)
            with self.assertRaises(FileExistsError):
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=RECEIPT)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(tuple(db.iterdump()), before)

    def test_failure_after_checkpoint_provision_rolls_back_whole_genesis(self):
        original = SessionEquityCheckpoint._bootstrap_in_transaction
        def fail_after_provision(self, *args, **kwargs):
            original(self, *args, **kwargs)
            raise RuntimeError("injected checkpoint acknowledgement failure")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "financial.db"
            with patch.object(SessionEquityCheckpoint, "_bootstrap_in_transaction",
                              fail_after_provision):
                with self.assertRaisesRegex(RuntimeError, "injected checkpoint"):
                    _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                            checkpoint_opening_receipt=RECEIPT)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
            with self.assertRaises(FileExistsError):
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt=RECEIPT)

    def test_revision_zero_checkpoint_does_not_prove_pristine_store(self):
        mutations = (
            ("UPDATE book_meta SET value='1' WHERE key='halted'",
             ValueError, "FINANCIAL_PROVISIONAL_GENESIS_ROWS_MISMATCH"),
            ("UPDATE reconciliation_guard SET state='FATAL'",
             ValueError, "FINANCIAL_PROVISIONAL_GENESIS_ROWS_MISMATCH"),
            # Ledger verification must reject a corrupt sequence before the
            # broader pristine-row comparison; do not bypass that guard.
            ("INSERT INTO sqlite_sequence VALUES('order_events',1)",
             LedgerIntegrityError, "LEDGER_STATE_CORRUPT"),
        )
        for mode in ("DELETE", "WAL"):
            for mutation, error_type, error_code in mutations:
                with self.subTest(mode=mode, mutation=mutation), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "financial.db"
                    _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                            checkpoint_opening_receipt=RECEIPT)
                    def inspect():
                        return _preflight_existing_financial_store(
                            path, session_id=SESSION, venue_config=CONFIG,
                            checkpoint_opening_receipt=RECEIPT)
                    self.assertIsNone(inspect())
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + mode)
                        db.execute(mutation)
                        self.assertEqual(SessionEquityCheckpoint(db).snapshot().revision, 0)
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                        before = tuple(db.iterdump())
                    with self.assertRaisesRegex(error_type, "^" + error_code + "$") as caught:
                        inspect()
                    self.assertIs(type(caught.exception), error_type)
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(tuple(db.iterdump()), before)
                    with self.assertRaises(FileExistsError):
                        _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                                checkpoint_opening_receipt=RECEIPT)
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(tuple(db.iterdump()), before)

    def test_bad_receipt_does_not_claim_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "financial.db"
            with self.assertRaisesRegex(ValueError, "INVALID_SESSION_RECEIPT"):
                _create_financial_store(path, session_id=SESSION, venue_config=CONFIG,
                                        checkpoint_opening_receipt="bad")
            self.assertFalse(path.exists())
