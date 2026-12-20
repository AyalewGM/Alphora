"""Restricted receipt genesis/recovery; no authenticated enrollment or OMS."""
from contextlib import closing
from decimal import Decimal as D
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora import _financial_genesis as genesis
from alphora import _financial_operation_registry as registry_module
from alphora._financial_operation_finalization import _finalize_committed_operation
from alphora._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
from alphora._financial_preflight import (
    _financial_state_commitment_locked, _preflight_existing_financial_store,
    _reference_financial_catalog,
)
from alphora._financial_transaction import _financial_write
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_config import _LocalVenueConfig

GENESIS = dict(session_id="2026-12-16",
               venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
               checkpoint_opening_receipt="a" * 64, receipt_bearing=True)
IDENTITY = dict(portfolio="portfolio", authority="authority", epoch="epoch")


class ReceiptGenesisRecoveryTests(unittest.TestCase):
    def test_genesis_commit_ack_uncertainty_does_not_allow_recreation(self):
        real_connect = sqlite3.connect
        for committed in (False, True):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "financial.db"
                class InterruptedCommit(sqlite3.Connection):
                    def execute(self, sql, *args):
                        if sql == "COMMIT":
                            if committed:
                                super().execute(sql, *args)
                            raise OSError("injected genesis COMMIT acknowledgement")
                        return super().execute(sql, *args)
                def connect(*args, **kwargs):
                    return real_connect(*args, factory=InterruptedCommit, **kwargs)
                with patch.object(genesis.sqlite3, "connect", side_effect=connect):
                    with self.assertRaisesRegex(OSError, "genesis COMMIT acknowledgement"):
                        genesis._create_financial_store(path, **GENESIS)
                self.assertTrue(path.exists())
                with closing(real_connect(path, isolation_level=None)) as db:
                    before = tuple(db.iterdump())
                    if not committed:
                        self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
                        self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
                with self.assertRaises(FileExistsError):
                    genesis._create_financial_store(path, **GENESIS)
                if committed:
                    # Pristine structural inspection is not authenticated enrollment.
                    self.assertIsNone(_preflight_existing_financial_store(path, **GENESIS))
                else:
                    with self.assertRaises(ValueError):
                        _preflight_existing_financial_store(path, **GENESIS)
                with closing(real_connect(path)) as db:
                    self.assertEqual(tuple(db.iterdump()), before)

    def test_real_genesis_receipt_finalization_does_not_reopen_as_pristine(self):
        self._exercise_receipt_recovery(scoped=False)

    def test_scoped_receipt_commit_and_finalization(self):
        self._exercise_receipt_recovery(scoped=True)

    def test_scoped_receipt_rolls_back_when_loss_arrives_after_append(self):
        self._exercise_receipt_recovery(scoped=True, late_loss=True)

    def _exercise_receipt_recovery(self, *, scoped, late_loss=False):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                store, registry, authority = (root / "financial.db", root / "registry.db",
                                              root / "authority.db")
                genesis._create_financial_store(store, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                self.assertIsNone(_preflight_existing_financial_store(store, **GENESIS))
                with closing(sqlite3.connect(authority)) as db:
                    db.execute("CREATE TABLE evidence (value TEXT)")
                    db.commit()
                with closing(sqlite3.connect(store, isolation_level=None)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                     (journal.lower(),))
                    db.execute("BEGIN IMMEDIATE")
                    prior = _financial_state_commitment_locked(db, catalog)
                    self.assertEqual(_receipt_history_locked(db, catalog), ())
                    op = dict(**IDENTITY, store=store, revision=0, prior=prior, operation="op")
                    args = {k: v for k, v in op.items() if k != "store"}
                    args["request_digest"] = "c" * 64
                    receipt = _append_receipt_locked(db, catalog, **args)
                    expected = _financial_state_commitment_locked(db, catalog)
                    self.assertNotEqual(prior, expected)
                    db.execute("ROLLBACK")
                stat = store.stat()
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                     (journal.lower(),))
                    db.execute(registry_module._OPERATION_DDL)
                    db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (1, "portfolio", "authority", str(authority), "epoch", None,
                                str(store), stat.st_dev, stat.st_ino, 0, prior, None, None, 0))
                    db.commit()
                registry_module._prearm_operation(registry, **op)
                staged = registry_module._stage_expected(registry, **op, expected=expected)
                # Fixture-only registry identity, not an authenticated authority.
                with closing(sqlite3.connect(store, isolation_level=None)) as db:
                    fence = registry_module._StagedCommitFence(
                        registry, **op, expected=expected, expected_catalog=catalog)
                    def owner(fence):
                        reads = {"receipts": lambda: _receipt_history_locked(db, catalog)}
                        if scoped:
                            return _scoped_financial_write(
                                db, reads, {"receipts": {"financial_operation_receipts_v1"}},
                                commit_fence=fence)
                        return _financial_write(db, reads, commit_fence=fence)

                    def attempt():
                        with owner(fence) as tx:
                            self.assertEqual(tx.apply("receipts", partial(
                                _append_receipt_locked, db, catalog, **args)), receipt)
                            if late_loss:
                                # Publish through the actual registry after provisional
                                # append and before the financial owner's final fence.
                                registry_module._publish_loss(
                                    registry, **IDENTITY, token="loss")

                    if late_loss:
                        with self.assertRaises(ValueError):
                            attempt()
                        self.assertFalse(db.in_transaction)
                        fresh = registry_module._StagedCommitFence(
                            registry, **op, expected=expected, expected_catalog=catalog)
                        with self.assertRaises(ValueError):
                            with owner(fresh):
                                self.fail("known LOSS reached a fresh callback")
                        self.assertFalse(db.in_transaction)
                    else:
                        attempt()
                if late_loss:
                    with closing(sqlite3.connect(store, isolation_level=None)) as cold:
                        cold.execute("BEGIN IMMEDIATE")
                        self.assertEqual(_receipt_history_locked(cold, catalog), ())
                        self.assertEqual(_financial_state_commitment_locked(cold, catalog), prior)
                        cold.execute("ROLLBACK")
                    with closing(sqlite3.connect(registry)) as cold:
                        row = cold.execute("SELECT * FROM veto_registry_v3").fetchone()
                    self.assertEqual(row, staged[:5] + ("loss",) + staged[6:])
                    continue
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                final_args = dict(store=store, expected_catalog=catalog,
                                  expected=expected, required_loss="loss", **args)
                final = _finalize_committed_operation(registry, **final_args)
                self.assertEqual(final, staged[:5] + ("loss",) + staged[6:9] +
                                 (1, expected, None, None, 0))
                self.assertEqual(_finalize_committed_operation(registry, **final_args), final)
                with closing(sqlite3.connect(store, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_receipt_history_locked(db, catalog), (receipt,))
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), expected)
                    db.execute("ROLLBACK")
                    before = tuple(db.iterdump())
                # Never accept populated receipt history via pristine genesis.
                with self.assertRaisesRegex(ValueError, "FINANCIAL_PROVISIONAL_GENESIS_ROWS_MISMATCH"):
                    _preflight_existing_financial_store(store, **GENESIS)
                with self.assertRaises(FileExistsError):
                    genesis._create_financial_store(store, **GENESIS)
                with closing(sqlite3.connect(store)) as db:
                    self.assertEqual(tuple(db.iterdump()), before)


    def test_staged_digest_does_not_authenticate_request_characterization(self):
        """Restricted seam characterization, NOT acceptance of wrong request.

        Replace with a pre-COMMIT rejection regression when trusted request
        binding is mandatory. Finalization must never legitimize this receipt.
        """
        self._exercise_adversarial_successor(rewrite=False)

    def test_matching_staged_digest_cannot_rewrite_predecessor_receipt(self):
        self._exercise_adversarial_successor(rewrite=True)

    def _exercise_adversarial_successor(self, *, rewrite):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                store, registry, authority = (root / "financial.db", root / "registry.db",
                                              root / "authority.db")
                genesis._create_financial_store(store, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                with closing(sqlite3.connect(authority)) as db:
                    db.execute("CREATE TABLE evidence (value TEXT)")
                    db.commit()
                with closing(sqlite3.connect(store, isolation_level=None)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                     (journal.lower(),))
                    db.execute("BEGIN IMMEDIATE")
                    # Seed one structurally valid predecessor in this fixture only.
                    initial = _financial_state_commitment_locked(db, catalog)
                    previous = _append_receipt_locked(
                        db, catalog, **IDENTITY, revision=0, prior=initial,
                        operation="previous", request_digest="a" * 64)
                    db.execute("COMMIT")
                    db.execute("BEGIN IMMEDIATE")
                    prior = _financial_state_commitment_locked(db, catalog)
                    op = dict(**IDENTITY, store=store, revision=1, prior=prior, operation="next")
                    trusted = {k: v for k, v in op.items() if k != "store"}
                    trusted["request_digest"] = "c" * 64
                    submitted = dict(trusted, request_digest=("c" if rewrite else "d") * 64)

                    def mutate():
                        if rewrite:
                            db.execute("UPDATE main.financial_operation_receipts_v1 "
                                       "SET request_digest=? WHERE successor=1", ("b" * 64,))
                        return _append_receipt_locked(db, catalog, **submitted)

                    receipt = mutate()
                    expected = _financial_state_commitment_locked(db, catalog)
                    self.assertNotEqual(expected, prior)
                    db.execute("ROLLBACK")
                    stat = store.stat()
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        reg.execute(registry_module._OPERATION_DDL)
                        reg.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (1, "portfolio", "authority", str(authority), "epoch", None,
                                     str(store), stat.st_dev, stat.st_ino, 1, prior, None, None, 0))
                        reg.commit()
                    registry_module._prearm_operation(registry, **op)
                    staged = registry_module._stage_expected(registry, **op, expected=expected)
                    fence = registry_module._StagedCommitFence(
                        registry, **op, expected=expected, expected_catalog=catalog)

                    def attempt():
                        reads = {"receipts": lambda: _receipt_history_locked(db, catalog)}
                        with _financial_write(db, reads, commit_fence=fence) as tx:
                            self.assertEqual(tx.apply("receipts", mutate), receipt)

                    if rewrite:
                        with self.assertRaises(ValueError):
                            attempt()
                    else:
                        # Current restricted fence only binds the first six fields.
                        # The wrong request is deliberately characterized, not approved.
                        attempt()
                    self.assertFalse(db.in_transaction)
                with closing(sqlite3.connect(store, isolation_level=None)) as cold:
                    cold.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_receipt_history_locked(cold, catalog),
                                     (previous,) if rewrite else (previous, receipt))
                    self.assertEqual(_financial_state_commitment_locked(cold, catalog),
                                     prior if rewrite else expected)
                    cold.execute("ROLLBACK")
                with closing(sqlite3.connect(registry)) as reg:
                    row = reg.execute("SELECT * FROM veto_registry_v3").fetchone()
                    self.assertEqual(row, staged if rewrite else staged[:13] + (1,))
                if not rewrite:
                    registry_module._publish_loss(registry, **IDENTITY, token="loss")
                    with self.assertRaises(ValueError):
                        _finalize_committed_operation(
                            registry, store=store, expected_catalog=catalog,
                            expected=expected, required_loss="loss", **trusted)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         staged[:5] + ("loss",) + staged[6:13] + (1,))
