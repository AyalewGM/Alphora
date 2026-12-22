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


    def test_recovery_capacity_counts_unposted_terminal_and_future_effects(self):
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest
        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "event-1", "order-a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "event-2", "order-a", "attempt-a", "FILLED", "fill-a", "b"*64),
            (3, "event-3", "order-b", "attempt-b", "ACCEPTED", None, "c"*64),
            (4, "event-4", "order-b", "attempt-b", "PARTIAL_FILL", "fill-b", "d"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                _append_receipt_locked(
                    db, catalog, portfolio=scope[0], authority=scope[1],
                    epoch=scope[2], operation="existing", revision=0,
                    prior="0"*64, request_digest="f"*64)
                before = _financial_state_evidence_locked(db, catalog)
                evidence = dict(scope=scope, revision=1, prior=before[0],
                                source=source, trusted_source_digest=source_pin,
                                quantities=(2, 2, 4, 1),
                                prospective=(("order-c", "attempt-c", 2),))
                pin, envelope = _quantity_capacity_evidence(**evidence)
                self.assertEqual(envelope, (6, 5))
                args = dict(evidence, trusted_capacity_digest=pin,
                            posted=(), trusted_prefix_digest=_effect_prefix_digest(()),
                            other_operation_receipts=1, other_additional_rows=0,
                            other_additional_encoded_bytes=0, other_max_cell_units=128)

                def check(**changes):
                    return _require_recovery_receipt_capacity_locked(
                        db, catalog, **dict(args, **changes))

                # 2 unposted + 5 future + 1 admission + 1 safety = 9
                # successor receipts, plus the existing receipt.
                limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"
                with patch(limit, 10):
                    self.assertEqual(check(), before)
                with patch(limit, 9):
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        check()
                    # Only the authenticated posted prefix earns credit.
                    self.assertEqual(check(
                        posted=effects[:1],
                        trusted_prefix_digest=_effect_prefix_digest(effects[:1])),
                        before)
                # Even a self-consistent witness for another epoch cannot
                # describe receipts enrolled under the current epoch.
                other_scope = scope[:2] + ("other-epoch",) + scope[3:]
                other_source_pin, _ = _project_source(
                    scope=other_scope, source=source)
                other_evidence = dict(evidence, scope=other_scope,
                                      trusted_source_digest=other_source_pin)
                other_pin, _ = _quantity_capacity_evidence(**other_evidence)
                with self.assertRaisesRegex(
                        ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                    check(**other_evidence, trusted_capacity_digest=other_pin)
                # A suffix starting at sequence 2 is intentionally invalid.
                # Do not invoke its rejecting digest builder outside the assertion.
                wrong_prefix = ((1, *effects[1][1:]),)
                for changes in (
                    dict(posted=effects[:1]),
                    dict(posted=effects[1:], trusted_prefix_digest=
                         _effect_prefix_digest(effects[:1])),
                    dict(posted=wrong_prefix, trusted_prefix_digest=
                         _effect_prefix_digest(wrong_prefix)),
                    dict(revision=0), dict(prior="e"*64),
                    dict(other_operation_receipts=0),
                    dict(other_operation_receipts=True),
                    dict(trusted_capacity_digest="0"*64),
                ):
                    with self.subTest(changes=changes), self.assertRaises(ValueError):
                        check(**changes)
                self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
            finally:
                db.execute("ROLLBACK")
