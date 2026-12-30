"""Actual SQLite V2 receipt storage; no operational owner/enrollment."""
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked
from alphora._financial_transaction import _financial_write, _reject_receipt_store
from alphora._financial_operation_registry import _StagedCommitFence
from alphora._receipt_persistence_v2 import (
    _RECEIPT_V2_DDL, _append_v2_observation_locked,
    _v2_history_locked, _v2_content_and_economics_locked,
    _reject_unsupported_receipt_catalog, _stage_v2_positive_observation_locked,
)
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.session_equity import SessionEquityCheckpoint


class ReceiptPersistenceV2Tests(unittest.TestCase):
    def test_checkpoint_and_receipt_share_transaction_and_cold_history(self):
        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                _create_financial_store(
                    path, session_id=session,
                    venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                    checkpoint_opening_receipt="a" * 64)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    # Explicit fixture installation only, not runtime migration.
                    db.execute(_RECEIPT_V2_DDL)
                    checkpoint = SessionEquityCheckpoint(db)
                    db.execute("BEGIN IMMEDIATE")
                    catalog = _catalog(db)
                    history = ()
                    full_prior = _financial_state_commitment_locked(db, catalog)
                    for n, mark in enumerate(("b" * 64, "c" * 64), 1):
                        prior, economic = _v2_content_and_economics_locked(db, catalog)
                        state = checkpoint._observe_in_transaction(
                            session_id=session, equity=D("99999") - n,
                            receipt=mark, expected_revision=n-1,
                            reconciled=True, marks_verified=True)
                        self.assertEqual(state.revision, n)
                        content, after_economic = _v2_content_and_economics_locked(db, catalog)
                        self.assertEqual(economic, after_economic)
                        row = _ReceiptV2(("portfolio", "authority", "epoch", session),
                                         0, 0, n, "observe-mark", "mark-" + str(n),
                                         "0" * 64, prior, content, economic, economic)
                        row = replace(row, request_digest=_request_digest_v2(row))
                        before_receipt = _financial_state_commitment_locked(db, catalog)
                        with self.assertRaises(ValueError):
                            _append_v2_observation_locked(
                                db, catalog, candidate=row, pinned_history=history,
                                pinned_content="f" * 64, pinned_economics=economic)
                        self.assertEqual(_v2_history_locked(db, catalog), history)
                        self.assertEqual(_append_v2_observation_locked(
                            db, catalog, candidate=row, pinned_history=history,
                            pinned_content=prior, pinned_economics=economic), row)
                        history += (row,)
                        self.assertNotEqual(_financial_state_commitment_locked(db, catalog),
                                            before_receipt)
                        self.assertEqual(_v2_content_and_economics_locked(db, catalog),
                                         (content, economic))
                    committed = _financial_state_commitment_locked(db, catalog)
                    self.assertNotEqual(committed, full_prior)
                    db.commit()
                    db.execute("BEGIN IMMEDIATE")
                    checkpoint._observe_in_transaction(
                        session_id=session, equity=D("98000"), receipt="d" * 64,
                        expected_revision=2, reconciled=True, marks_verified=True)
                    db.rollback()
                    with self.assertRaisesRegex(ValueError, "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                        _reject_receipt_store(db)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        with _financial_write(db, {"catalog": lambda: _catalog(db)}):
                            self.fail("unsupported receipt store reached generic owner")
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        checkpoint.observe(session_id=session, equity=D("98000"),
                                           receipt="d" * 64, expected_revision=2,
                                           reconciled=True, marks_verified=True)
                    self.assertEqual(checkpoint.snapshot().revision, 2)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        _reject_unsupported_receipt_catalog(catalog)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        _StagedCommitFence(Path(tmp) / "registry.db",
                            portfolio="portfolio", authority="authority", epoch="epoch",
                            store=path, revision=2, prior=committed, operation="mark-3",
                            expected="e" * 64, expected_catalog=catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_v2_history_locked(db, catalog), history)
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), committed)
                    self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction().revision, 2)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    db.rollback()

    def test_unknown_namespace_is_not_a_legacy_fixture(self):
        for name in ("financial_operation_receipts_v9",
                     "FINANCIAL_OPERATION_RECEIPTS_V2"):
            with self.subTest(name=name), closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE TABLE " + name + " (value TEXT)")
                with self.assertRaisesRegex(ValueError, "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                    _reject_receipt_store(db)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                    _reject_unsupported_receipt_catalog(_catalog(db))


    def test_stage_aborts_whole_owner_on_caught_failure(self):
        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                _create_financial_store(
                    path, session_id=session,
                    venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                    checkpoint_opening_receipt="a" * 64)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_V2_DDL)
                    checkpoint = SessionEquityCheckpoint(db)
                    # Construct expected pins in a rolled-back fixture transaction.
                    db.execute("BEGIN IMMEDIATE")
                    catalog = _catalog(db)
                    original = _financial_state_commitment_locked(db, catalog)
                    initial = checkpoint._snapshot_in_transaction()
                    content, economics = _v2_content_and_economics_locked(db, catalog)
                    mark = dict(session_id=session, equity=D("99999"), receipt="b" * 64,
                                expected_revision=0, reconciled=True, marks_verified=True)
                    expected_state = checkpoint._observe_in_transaction(**mark)
                    successor, after_economics = _v2_content_and_economics_locked(db, catalog)
                    row = _ReceiptV2(("portfolio", "authority", "epoch", session),
                                     0, 0, 1, "observe-mark", "mark-1", "0" * 64,
                                     content, successor, economics, after_economics)
                    row = replace(row, request_digest=_request_digest_v2(row))
                    _append_v2_observation_locked(
                        db, catalog, candidate=row, pinned_history=(),
                        pinned_content=content, pinned_economics=economics)
                    expected = _financial_state_commitment_locked(db, catalog)
                    db.rollback()
                    before_dump = tuple(db.iterdump())

                    def stage(**overrides):
                        args = dict(candidate=row, pinned_full_prior=original,
                                    pinned_full_expected=expected, equity=mark["equity"],
                                    mark_receipt=mark["receipt"], expected_checkpoint_revision=0,
                                    reconciled=True, marks_verified=True)
                        args.update(overrides)
                        return _stage_v2_positive_observation_locked(db, catalog, **args)

                    def after_insert(*args, **kwargs):
                        _append_v2_observation_locked(*args, **kwargs)
                        raise RuntimeError("after insert")

                    target = "alphora._receipt_persistence_v2._append_v2_observation_locked"
                    for fault in ("before-insert", "after-insert", "wrong-full-pin", "loss"):
                        with self.subTest(fault=fault):
                            db.execute("BEGIN IMMEDIATE")
                            with self.assertRaises((RuntimeError, ValueError)):
                                if fault == "before-insert":
                                    with patch(target, side_effect=RuntimeError("before insert")):
                                        stage()
                                elif fault == "after-insert":
                                    with patch(target, side_effect=after_insert):
                                        stage()
                                elif fault == "wrong-full-pin":
                                    stage(pinned_full_expected="f" * 64)
                                else:
                                    stage(equity=D("98000"))
                            # A caught error cannot commit the checkpoint-only change.
                            self.assertFalse(db.in_transaction)
                            db.commit()
                            self.assertEqual(tuple(db.iterdump()), before_dump)
                            with closing(sqlite3.connect(path, isolation_level=None)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_v2_history_locked(cold, catalog), ())
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog),
                                                 original)
                                self.assertEqual(SessionEquityCheckpoint(cold)._snapshot_in_transaction(),
                                                 initial)
                                self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(),
                                                 [("ok",)])
                                cold.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(stage(), expected_state)
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), expected)
                    self.assertEqual(_v2_history_locked(db, catalog), (row,))
                    db.rollback()  # A provisional stage has no commit authority.
                    self.assertEqual(tuple(db.iterdump()), before_dump)
