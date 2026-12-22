"""Bounded successor receipt headroom; not admission or runtime authority."""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from alphora._financial_operation_receipt import (
    _RECEIPT_DDL, _append_receipt_locked, _require_successor_receipt_capacity_locked,
)
from alphora._financial_preflight import (
    _catalog, _financial_state_evidence_locked, _commitment_row,
    _COMMITMENT_MAX_CELL_UNITS,
)


class SuccessorReceiptCapacityTests(unittest.TestCase):
    def test_exact_receipt_growth_includes_count_frame_and_cell_bound(self):
        module = "alphora._financial_preflight."
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                def append(revision):
                    return _append_receipt_locked(
                        db, catalog, portfolio="p" * 128, authority="a" * 128,
                        epoch="e" * 128, operation=str(revision).zfill(128),
                        revision=revision, prior="0" * 64,
                        request_digest="f" * 64)
                for revision in range(9):
                    append(revision)
                before = _financial_state_evidence_locked(db, catalog)
                row = (10, "p" * 128, "a" * 128, "e" * 128,
                       str(9).zfill(128), "0" * 64, "f" * 64)
                growth = len(_commitment_row(row)) + 8 + 1
                def check(**overrides):
                    args = dict(outstanding_receipts=1, other_additional_rows=0,
                                other_additional_encoded_bytes=0,
                                other_max_cell_units=_COMMITMENT_MAX_CELL_UNITS)
                    args.update(overrides)
                    return _require_successor_receipt_capacity_locked(
                        db, catalog, **args)
                with patch(module + "_COMMITMENT_MAX_ROWS", 10), patch(
                        module + "_COMMITMENT_MAX_ENCODED_BYTES", before[2] + growth):
                    self.assertEqual(check(), before)
                    for changes in (dict(other_additional_rows=1),
                                    dict(other_additional_encoded_bytes=1),
                                    dict(other_max_cell_units=_COMMITMENT_MAX_CELL_UNITS + 1),
                                    dict(outstanding_receipts=2)):
                        with self.subTest(changes=changes), self.assertRaisesRegex(
                                ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                            check(**changes)
                    self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
                    self.assertEqual(append(9), row)
                    after = _financial_state_evidence_locked(db, catalog)
                    self.assertEqual(after[1:], (10, before[2] + growth))
            finally:
                db.execute("ROLLBACK")

    def test_malformed_or_unbounded_capacity_is_not_admission(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                before = _financial_state_evidence_locked(db, catalog)
                for field, value in (("outstanding_receipts", 0),
                                     ("outstanding_receipts", True),
                                     ("other_additional_rows", -1),
                                     ("other_additional_encoded_bytes", False),
                                     ("other_max_cell_units", -1),
                                     ("other_max_cell_units", "1")):
                    args = dict(outstanding_receipts=1, other_additional_rows=0,
                                other_additional_encoded_bytes=0,
                                other_max_cell_units=128)
                    args[field] = value
                    with self.subTest(field=field, value=value), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_CAPACITY_ENVELOPE_INVALID"):
                        _require_successor_receipt_capacity_locked(db, catalog, **args)
                self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
            finally:
                db.execute("ROLLBACK")
            with self.assertRaisesRegex(ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                _require_successor_receipt_capacity_locked(
                    db, catalog, outstanding_receipts=1, other_additional_rows=0,
                    other_additional_encoded_bytes=0, other_max_cell_units=128)
