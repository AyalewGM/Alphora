"""Fresh-genesis V3 receipt catalog and noncircular commitment domains."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import (
    _catalog, _financial_state_evidence_locked, _reference_financial_catalog,
)
from alphora._financial_transaction import _reject_unsupported_receipt_store
from alphora.broker._local_venue_config import _LocalVenueConfig

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))


class SegmentReceiptPersistenceTests(unittest.TestCase):
    def test_fresh_genesis_is_opt_in_and_legacy_owner_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new.db"
            args = dict(session_id=SESSION, venue_config=CONFIG,
                        checkpoint_opening_receipt="a" * 64)
            _create_financial_store(path, **args, segment_bearing=True)
            catalog = _reference_financial_catalog(**args, segment_bearing=True)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_catalog(db), catalog)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                    _reject_unsupported_receipt_store(db)
                before = tuple(_financial_state_evidence_locked(db, catalog, domain=d)[0]
                               for d in ("full", "receipt-content-v3", "receipt-economics-v3"))
                self.assertEqual(len(set(before)), 3)
                # Deliberately malformed fixture row, never admitted as a receipt:
                # every row must affect full-state commitment, even malformed.
                db.execute("INSERT INTO main.financial_operation_receipts_v3 VALUES (1,'x','bad')")
                after = tuple(_financial_state_evidence_locked(db, catalog, domain=d)[0]
                              for d in ("full", "receipt-content-v3", "receipt-economics-v3"))
                self.assertNotEqual(before[0], after[0])
                self.assertEqual(before[1:], after[1:])
                with self.assertRaises(ValueError):
                    _financial_state_evidence_locked(db, catalog, domain="receipt-content-v2")
                db.execute("ROLLBACK")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM financial_operation_receipts_v3").fetchone(), (0,))
            with self.assertRaises(FileExistsError):
                _create_financial_store(path, **args, segment_bearing=True)
            for changes in (dict(receipt_bearing=True), dict(capacity_bearing=True),
                            dict(checkpoint_opening_receipt=None)):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    _create_financial_store(Path(directory) / "invalid.db",
                                            **(args | changes), segment_bearing=True)
            self.assertFalse((Path(directory) / "invalid.db").exists())
