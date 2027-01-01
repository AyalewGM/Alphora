"""Fresh-genesis V3 receipt catalog and noncircular commitment domains."""
from contextlib import closing
from dataclasses import astuple, replace
import hashlib
import json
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
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora._session_segment_history import _SessionBoundaryV3
from alphora._segment_receipt_persistence_v3 import _segment_history_locked, _encode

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


    def _persist_fixture(self, path):
        # Test-only direct writes: structural evidence, not operational authority.
        args = dict(session_id=SESSION, venue_config=CONFIG,
                    checkpoint_opening_receipt="a" * 64, segment_bearing=True)
        _create_financial_store(path, **args)
        catalog = _reference_financial_catalog(**args)
        scope = ("portfolio", "authority", "epoch", SESSION)
        next_scope = (*scope[:3], "2026-12-17")
        def d(n):
            return f"{n:064x}"
        def frame(payload):
            return hashlib.sha256(json.dumps(
                payload, ensure_ascii=True, separators=(",", ":"),
                allow_nan=False).encode("ascii")).hexdigest()
        first = _ReceiptV2(scope, 1, 1, 1, "observe-mark", "m" * 128,
                           d(0), d(1), d(2), d(10), d(10))
        first = replace(first, request_digest=_request_digest_v2(first))
        boundary = _SessionBoundaryV3(2, "roll", SESSION, next_scope[3], 1, 2, 1,
                                      d(2), d(3), d(10), d(11), d(80), d(81), d(90))
        rows = (first, boundary)
        chain = frame(("alphora-segment-genesis-v3", scope, 1, 1, d(1), d(10), d(90)))
        for tag, row in zip(("observation-or-order-v2", "boundary-v3"), rows):
            chain = frame(("alphora-segment-chain-v3", chain, tag, astuple(row)))
        pins = dict(genesis_scope=scope, genesis_session_revision=1, policy_revision=1,
                    genesis=d(1), economic_genesis=d(10), origin_history_receipt=d(90),
                    pinned_revision=2, pinned_scope=next_scope, pinned_session_revision=2,
                    pinned_head=d(3), pinned_economic_head=d(11), pinned_chain=chain)
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                           [(row.successor, row.instance, _encode(row)) for row in rows])
        return catalog, rows, pins

    def test_reader_reopens_mixed_history_and_rejects_pin_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            catalog, rows, pins = self._persist_fixture(path)
            for _ in range(2):
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN")
                    self.assertEqual(_segment_history_locked(db, catalog, pins=pins), rows)
                    for key, value in (("pinned_chain", "0" * 64),
                                       ("pinned_revision", 1),
                                       ("pinned_session_revision", 1)):
                        with self.subTest(key=key), self.assertRaises(ValueError):
                            _segment_history_locked(db, catalog, pins=pins | {key: value})
                    db.execute("ROLLBACK")
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for sql in (
                    "DELETE FROM main.financial_operation_receipts_v3 WHERE successor=2",
                    "UPDATE main.financial_operation_receipts_v3 SET successor=3 WHERE successor=1",
                    "UPDATE main.financial_operation_receipts_v3 SET instance='wrong' WHERE successor=1",
                ):
                    with self.subTest(sql=sql):
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(sql)
                        with self.assertRaises(ValueError):
                            _segment_history_locked(db, catalog, pins=pins)
                        db.execute("ROLLBACK")

    def test_reader_bounds_both_fields_before_materialization(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            catalog, _, pins = self._persist_fixture(path)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for column, value in (
                    ("instance", "x\0" + "z" * 1000000),
                    ("evidence", "x\0" + "z" * 1000000),
                    ("instance", "x" * 129),
                    ("evidence", "x" * 4097),
                    ("instance", "é" * 65),
                    ("evidence", "é" * 2049),
                    ("instance", b"x"), ("evidence", b"x"),
                    ("instance", ""), ("evidence", ""),
                ):
                    with self.subTest(column=column, size=len(value)):
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(f"UPDATE main.financial_operation_receipts_v3 SET {column}=? "
                                   "WHERE successor=1", (value,))
                        statements = []
                        db.set_trace_callback(statements.append)
                        try:
                            with self.assertRaisesRegex(ValueError, "V3_SEGMENT_RECEIPT_PERSISTENCE_UNVERIFIED"):
                                _segment_history_locked(db, catalog, pins=pins)
                        finally:
                            db.set_trace_callback(None)
                            db.execute("ROLLBACK")
                        self.assertFalse(any("SELECT instance,evidence FROM" in sql
                                             for sql in statements), statements)
