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


def _append_posting(db, catalog, scope, source, effects, revision, prior,
                    operation, start, end, *, loss="loss"):
    """Synthetic request-linked receipt, not authenticated settlement."""
    from alphora._settlement_effect_projection import (
        _project_source, _contiguous_recovery_digest,
    )
    from alphora._settlement_request_evidence import _effect_prefix_digest
    pin, _ = _project_source(scope=scope, source=source)
    digest = _contiguous_recovery_digest(
        scope=scope, revision=revision, prior=prior, loss=loss,
        operation=operation, source=source, trusted_source_digest=pin,
        posted=effects[:start],
        trusted_prefix_digest=_effect_prefix_digest(effects[:start]), end=end)
    return _append_receipt_locked(
        db, catalog, portfolio=scope[0], authority=scope[1], epoch=scope[2],
        operation=operation, revision=revision, prior=prior,
        request_digest=digest)


class SuccessorReceiptCapacityTests(unittest.TestCase):
    def test_recovery_capacity_rejects_conflicting_sticky_loss_receipts(self):
        """Matching request digests cannot prove two LOSS tokens in one epoch."""
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "a", "attempt-a", "PARTIAL_FILL", "fill-a", "b"*64),
            (3, "e3", "a", "attempt-a", "FILLED", "fill-b", "c"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        for second_loss in ("loss", "different-loss"):
            with self.subTest(second_loss=second_loss), closing(
                    sqlite3.connect(":memory:", isolation_level=None)) as db:
                db.execute(_RECEIPT_DDL)
                catalog = _catalog(db)
                db.execute("BEGIN IMMEDIATE")
                try:
                    for i, loss in enumerate(("loss", second_loss)):
                        _append_posting(
                            db, catalog, scope, source, effects, i,
                            _financial_state_evidence_locked(db, catalog)[0],
                            f"op-{i}", i, i+1, loss=loss)
                    before = _financial_state_evidence_locked(db, catalog)
                    evidence = dict(scope=scope, revision=2, prior=before[0],
                                    source=source, trusted_source_digest=source_pin,
                                    quantities=(2, 1, 1), prospective=())
                    pin, _ = _quantity_capacity_evidence(**evidence)
                    args = dict(
                        evidence, trusted_capacity_digest=pin, posted=effects,
                        trusted_prefix_digest=_effect_prefix_digest(effects),
                        trusted_loss="loss", posted_receipts=((1, "loss", 3, 1),
                                         (2, second_loss, 3, 2)),
                        other_operation_receipts=1, other_additional_rows=0,
                        other_additional_encoded_bytes=0, other_max_cell_units=128)
                    limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"
                    with patch(limit, 3):
                        if second_loss == "loss":
                            self.assertEqual(_require_recovery_receipt_capacity_locked(
                                db, catalog, **args), before)
                            # Even a completely consistent receipt history must
                            # not earn credit without a matching registry LOSS pin.
                            for registry_loss in (None, "registry-other-loss"):
                                with self.subTest(registry_loss=registry_loss), \
                                        self.assertRaisesRegex(
                                            ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                                    _require_recovery_receipt_capacity_locked(
                                        db, catalog, **dict(args, trusted_loss=registry_loss))
                        else:
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                                _require_recovery_receipt_capacity_locked(db, catalog, **args)
                    self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
                finally:
                    db.execute("ROLLBACK")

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
                _append_posting(
                    db, catalog, scope, source, effects, 0,
                    _financial_state_evidence_locked(db, catalog)[0],
                    "existing", 0, 1)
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
                    # A digest alone cannot earn credit; bind the receipt.
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                        check(posted=effects[:1],
                              trusted_prefix_digest=_effect_prefix_digest(effects[:1]))
                    self.assertEqual(check(
                        posted=effects[:1],
                        trusted_prefix_digest=_effect_prefix_digest(effects[:1]),
                        trusted_loss="loss", posted_receipts=((1, "loss", len(source), 1),)),
                        before)
                    for witness in (((1, "other-loss", len(source), 1),),
                                    ((1, "loss", 2, 1),),
                                    ((2, "loss", len(source), 1),)):
                        with self.assertRaises(ValueError):
                            check(posted=effects[:1],
                                  trusted_prefix_digest=_effect_prefix_digest(effects[:1]),
                                  trusted_loss="loss", posted_receipts=witness)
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

    def test_release_posting_preserves_capacity_for_another_accepted_order(self):
        """Synthetic pins only: receipt growth and credit must balance.

        A terminal release of three shares is one unposted effect, not zero
        and not three receipts. A second accepted order retains its future
        receipt and the safety reserve survives both postings.
        """
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "b", "attempt-b", "ACCEPTED", None, "b"*64),
            (3, "e3", "a", "attempt-a", "PARTIAL_FILL", "fill-a", "c"*64),
            (4, "e4", "a", "attempt-a", "CANCELLED_RELEASE", None, "d"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                def append(revision, prior):
                    # Synthetic receipt, not proof of financial posting.
                    return _append_receipt_locked(
                        db, catalog, portfolio=scope[0], authority=scope[1],
                        epoch=scope[2], operation=f"op-{revision}",
                        revision=revision, prior=prior, request_digest="f"*64)

                def check(revision, prior, posted, prospective=()):
                    evidence = dict(
                        scope=scope, revision=revision, prior=prior,
                        source=source, trusted_source_digest=source_pin,
                        quantities=(5, 1, 2, 3), prospective=prospective)
                    pin, _ = _quantity_capacity_evidence(**evidence)
                    return _require_recovery_receipt_capacity_locked(
                        db, catalog, **evidence, trusted_capacity_digest=pin,
                        posted=posted,
                        trusted_prefix_digest=_effect_prefix_digest(posted),
                        trusted_loss="loss", posted_receipts=tuple((2+i, "loss", len(source), i+1)
                                              for i in range(len(posted))),
                        other_operation_receipts=1, other_additional_rows=0,
                        other_additional_encoded_bytes=0,
                        other_max_cell_units=128)

                append(0, "0"*64)
                for posted_count in range(3):
                    revision = 1 + posted_count
                    before = _financial_state_evidence_locked(db, catalog)
                    posted = effects[:posted_count]
                    # Existing receipts + unposted effects + one future
                    # effect for B + one safety receipt = exactly five.
                    with patch(limit, 5):
                        self.assertEqual(check(revision, before[0], posted),
                                         before)
                        if posted_count:
                            with self.assertRaisesRegex(
                                    ValueError,
                                    "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                                check(revision, before[0], posted[:-1])
                        with self.assertRaisesRegex(
                                ValueError,
                                "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                            check(revision, before[0], posted,
                                  (("c", "attempt-c", 1),))
                        self.assertEqual(
                            _financial_state_evidence_locked(db, catalog),
                            before)
                    with patch(limit, 4), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        check(revision, before[0], posted)
                    if posted_count < 2:
                        _append_posting(
                            db, catalog, scope, source, effects, revision,
                            before[0], f"op-{revision}", posted_count,
                            posted_count + 1)
                        with self.assertRaisesRegex(
                                ValueError,
                                "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                            check(revision, before[0], posted)
            finally:
                db.execute("ROLLBACK")


    def test_recovery_byte_budget_survives_receipt_count_digit_transition(self):
        """Reserve worst-case encoded bytes for other obligations and safety.

        Synthetic pins/receipts, not authenticated settlement. Crossing
        successor 9 -> 10 must include the table-count frame growth once,
        and posting a short-index receipt cannot increase the reserved
        upper bound for the same remaining obligations.
        """
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("p"*128, "a"*128, "e"*128, "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "b", "attempt-b", "ACCEPTED", None, "b"*64),
            (3, "e3", "a", "attempt-a", "PARTIAL_FILL", "fill-a", "c"*64),
            (4, "e4", "a", "attempt-a", "EXPIRED_RELEASE", None, "d"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ENCODED_BYTES"
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                def append(revision, prior):
                    return _append_receipt_locked(
                        db, catalog, portfolio=scope[0], authority=scope[1],
                        epoch=scope[2], operation=str(revision).zfill(128),
                        revision=revision, prior=prior, request_digest="f"*64)

                for revision in range(8):
                    append(revision, "0"*64)
                initial = _financial_state_evidence_locked(db, catalog)
                worst_row = (12, *scope[:3], "o"*128, "0"*64, "f"*64)
                framed = 8 + len(_commitment_row(worst_row))
                # 8 existing + 2 unposted + 1 future + 1 safety = 12.
                # Reserve other-table growth separately, with no credit.
                other_bytes = 37
                budget = initial[2] + 4 * framed + 1 + other_bytes
                for count in range(3):
                    revision = 8 + count
                    before = _financial_state_evidence_locked(db, catalog)
                    posted = effects[:count]
                    evidence = dict(
                        scope=scope, revision=revision, prior=before[0],
                        source=source, trusted_source_digest=source_pin,
                        quantities=(5, 1, 2, 3), prospective=())
                    pin, _ = _quantity_capacity_evidence(**evidence)
                    args = dict(
                        evidence, trusted_capacity_digest=pin, posted=posted,
                        trusted_prefix_digest=_effect_prefix_digest(posted),
                        trusted_loss="loss", posted_receipts=tuple((9+i, "loss", len(source), i+1)
                                              for i in range(count)),
                        other_operation_receipts=1, other_additional_rows=0,
                        other_additional_encoded_bytes=other_bytes,
                        other_max_cell_units=128)
                    # Index 9 is one byte shorter than the worst row;
                    # the table count grows by one byte only at 10.
                    required = budget - (1 if count else 0)
                    with patch(limit, required):
                        self.assertEqual(
                            _require_recovery_receipt_capacity_locked(
                                db, catalog, **args), before)
                    with patch(limit, required - 1), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        _require_recovery_receipt_capacity_locked(
                            db, catalog, **args)
                    self.assertEqual(
                        _financial_state_evidence_locked(db, catalog), before)
                    if count < 2:
                        _append_posting(
                            db, catalog, scope, source, effects, revision,
                            before[0], str(revision).zfill(128), count, count+1)
            finally:
                db.execute("ROLLBACK")

    def test_pristine_receipt_epoch_cannot_credit_posted_effect(self):
        """No posted-effect credit without any committed successor receipt."""
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "a", "attempt-a", "FILLED", "fill-a", "b"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                before = _financial_state_evidence_locked(db, catalog)
                evidence = dict(scope=scope, revision=0, prior=before[0],
                                source=source, trusted_source_digest=source_pin,
                                quantities=(1, 1), prospective=())
                pin, _ = _quantity_capacity_evidence(**evidence)

                def check(posted):
                    return _require_recovery_receipt_capacity_locked(
                        db, catalog, **evidence, trusted_capacity_digest=pin,
                        posted=posted,
                        trusted_prefix_digest=_effect_prefix_digest(posted),
                        other_operation_receipts=1, other_additional_rows=0,
                        other_additional_encoded_bytes=0, other_max_cell_units=128)

                with patch(limit, 2):
                    self.assertEqual(check(()), before)
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                        check(effects)
                with patch(limit, 1):
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        check(())
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                        check(effects)
                self.assertEqual(
                    _financial_state_evidence_locked(db, catalog), before)
            finally:
                db.execute("ROLLBACK")


    def test_unrelated_receipt_cannot_credit_forged_matching_prefix(self):
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "a", "attempt-a", "FILLED", "fill-a", "b"*64),
        )
        source_pin, effects = _project_source(scope=scope, source=source)
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                prior = _financial_state_evidence_locked(db, catalog)[0]
                _append_receipt_locked(
                    db, catalog, portfolio=scope[0], authority=scope[1],
                    epoch=scope[2], operation="unrelated", revision=0,
                    prior=prior, request_digest="f"*64)
                before = _financial_state_evidence_locked(db, catalog)
                evidence = dict(scope=scope, revision=1, prior=before[0],
                                source=source, trusted_source_digest=source_pin,
                                quantities=(1, 1), prospective=())
                pin, _ = _quantity_capacity_evidence(**evidence)
                args = dict(evidence, trusted_capacity_digest=pin,
                            other_operation_receipts=1, other_additional_rows=0,
                            other_additional_encoded_bytes=0, other_max_cell_units=128)
                for witnesses in ((), ((1, "loss", 2, 1),)):
                    with self.assertRaisesRegex(
                            ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                        _require_recovery_receipt_capacity_locked(
                            db, catalog, **args, posted=effects,
                            trusted_prefix_digest=_effect_prefix_digest(effects),
                            trusted_loss="loss", posted_receipts=witnesses)
                self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
            finally:
                db.execute("ROLLBACK")


    def test_historical_source_growth_and_rolled_back_receipt_credit(self):
        """Synthetic receipt linkage survives growth, not rollback or replay."""
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "a", "attempt-a", "FILLED", "fill-a", "b"*64),
            (3, "e3", "b", "attempt-b", "ACCEPTED", None, "c"*64),
            (4, "e4", "b", "attempt-b", "FILLED", "fill-b", "d"*64),
        )
        pin, effects = _project_source(scope=scope, source=source)
        _, first_effects = _project_source(scope=scope, source=source[:2])
        self.assertEqual(first_effects, effects[:1])
        first_witness = (1, "loss", 2, 1)
        second_witness = (2, "loss", 4, 2)
        error = "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            _append_posting(
                db, catalog, scope, source[:2], first_effects, 0,
                _financial_state_evidence_locked(db, catalog)[0], "op-1", 0, 1)
            db.execute("COMMIT")
            db.execute("BEGIN IMMEDIATE")
            try:
                before = _financial_state_evidence_locked(db, catalog)

                def check(revision, prior, posted, witnesses):
                    evidence = dict(
                        scope=scope, revision=revision, prior=prior,
                        source=source, trusted_source_digest=pin,
                        quantities=(1, 1, 1, 1), prospective=())
                    capacity_pin, _ = _quantity_capacity_evidence(**evidence)
                    return _require_recovery_receipt_capacity_locked(
                        db, catalog, **evidence,
                        trusted_capacity_digest=capacity_pin, posted=posted,
                        trusted_prefix_digest=_effect_prefix_digest(posted),
                        trusted_loss="loss", posted_receipts=witnesses, other_operation_receipts=1,
                        other_additional_rows=0,
                        other_additional_encoded_bytes=0, other_max_cell_units=128)

                with patch(limit, 3):
                    # One committed receipt + one outstanding + one safety.
                    self.assertEqual(
                        check(1, before[0], effects[:1], (first_witness,)), before)
                    with self.assertRaisesRegex(ValueError, error):
                        check(1, before[0], effects[:1], ((1, "loss", 4, 1),))

                    db.execute("SAVEPOINT provisional_posting")
                    _append_posting(
                        db, catalog, scope, source, effects, 1, before[0],
                        "op-2", 1, 2)
                    staged = _financial_state_evidence_locked(db, catalog)
                    witnesses = (first_witness, second_witness)
                    self.assertEqual(check(2, staged[0], effects, witnesses), staged)
                    for invalid in ((first_witness, first_witness),
                                    (second_witness, first_witness),
                                    (first_witness, (2, "loss", 2, 2))):
                        with self.assertRaises(ValueError):
                            check(2, staged[0], effects, invalid)
                    db.execute("ROLLBACK TO provisional_posting")
                    db.execute("RELEASE provisional_posting")
                    self.assertEqual(_financial_state_evidence_locked(db, catalog),
                                     before)
                    with self.assertRaisesRegex(ValueError, error):
                        check(2, staged[0], effects, witnesses)
                    with self.assertRaisesRegex(ValueError, error):
                        check(1, before[0], effects, witnesses)
                    self.assertEqual(
                        check(1, before[0], effects[:1], (first_witness,)), before)
                with patch(limit, 2), self.assertRaisesRegex(
                        ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                    check(1, before[0], effects[:1], (first_witness,))
                self.assertEqual(_financial_state_evidence_locked(db, catalog), before)
            finally:
                db.execute("ROLLBACK")

    def test_committed_multi_effect_receipt_cold_reopen(self):
        """One committed batch may credit two effects, not future orders.

        Synthetic receipt-only fixture; no actual posting or authority.
        A cold connection must reconstruct the same reservation in both
        journal modes, and an incomplete witness cannot claim the batch.
        """
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "e1", "a", "attempt-a", "ACCEPTED", None, "a"*64),
            (2, "e2", "b", "attempt-b", "ACCEPTED", None, "b"*64),
            (3, "e3", "a", "attempt-a", "FILLED", "fill-a", "c"*64),
            (4, "e4", "b", "attempt-b", "FILLED", "fill-b", "d"*64),
            (5, "e5", "c", "attempt-c", "ACCEPTED", None, "e"*64),
        )
        pin, effects = _project_source(scope=scope, source=source)
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"

        def check(db, catalog, revision, posted, witnesses, prospective=()):
            before = _financial_state_evidence_locked(db, catalog)
            evidence = dict(
                scope=scope, revision=revision, prior=before[0],
                source=source, trusted_source_digest=pin,
                quantities=(1, 1, 1, 1, 1), prospective=prospective)
            capacity_pin, _ = _quantity_capacity_evidence(**evidence)
            return _require_recovery_receipt_capacity_locked(
                db, catalog, **evidence, trusted_capacity_digest=capacity_pin,
                posted=posted, trusted_prefix_digest=_effect_prefix_digest(posted),
                trusted_loss="loss", posted_receipts=witnesses, other_operation_receipts=1,
                other_additional_rows=0, other_additional_encoded_bytes=0,
                other_max_cell_units=128)

        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                path = Path(directory) / "receipts.sqlite"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(db.execute(
                        "PRAGMA journal_mode=" + mode).fetchone()[0].upper(), mode)
                    db.execute(_RECEIPT_DDL)
                    catalog = _catalog(db)
                    db.execute("BEGIN IMMEDIATE")
                    before = _financial_state_evidence_locked(db, catalog)
                    # Two unposted, one future and one safety receipt.
                    with patch(limit, 4):
                        self.assertEqual(check(db, catalog, 0, (), ()), before)
                    with patch(limit, 3), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        check(db, catalog, 0, (), ())
                    _append_posting(db, catalog, scope, source, effects, 0,
                                    before[0], "batch-1", 0, 2)
                    committed = _financial_state_evidence_locked(db, catalog)
                    db.execute("COMMIT")

                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(db.execute(
                        "PRAGMA journal_mode").fetchone()[0].upper(), mode)
                    self.assertEqual(_catalog(db), catalog)
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        self.assertEqual(
                            _financial_state_evidence_locked(db, catalog), committed)
                        witness = ((1, "loss", len(source), 2),)
                        # One historical batch + one future + one safety.
                        with patch(limit, 3):
                            self.assertEqual(
                                check(db, catalog, 1, effects, witness), committed)
                            for posted, witnesses in (
                                (effects[:1], ((1, "loss", len(source), 1),)),
                                (effects, ()),
                                (effects, ((1, "loss", 4, 2),)),
                            ):
                                with self.assertRaises(ValueError):
                                    check(db, catalog, 1, posted, witnesses)
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                                check(db, catalog, 1, effects, witness,
                                      (("d", "attempt-d", 1),))
                        with patch(limit, 2), self.assertRaisesRegex(
                                ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                            check(db, catalog, 1, effects, witness)
                        self.assertEqual(
                            _financial_state_evidence_locked(db, catalog), committed)
                    finally:
                        db.execute("ROLLBACK")

