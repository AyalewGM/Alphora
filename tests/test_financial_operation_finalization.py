"""Restricted finalization integration regressions; no runtime admission."""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_operation_finalization import _finalize_committed_operation
from alphora._financial_operation_receipt import (
    _RECEIPT_DDL, _append_receipt_locked, _receipt_history_locked,
)
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _prearm_operation, _stage_expected, _publish_loss,
    _StagedCommitFence,
)
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked
from alphora._financial_transaction import _financial_write
from alphora._independent_veto_prepare import _open


class FinalizationTests(unittest.TestCase):
    def fixture(self, directory, journal):
        registry, authority, store = [Path(directory) / n for n in
                                      ("registry.db", "authority.db", "financial.db")]
        with closing(sqlite3.connect(authority)) as db:
            db.execute("CREATE TABLE evidence (value TEXT)")
        identity = dict(portfolio="portfolio", authority="authority", epoch="epoch")
        with closing(sqlite3.connect(store, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute("CREATE TABLE obligations (amount TEXT NOT NULL)")
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN")
            prior = _financial_state_commitment_locked(db, catalog)
            db.execute("ROLLBACK")
        stat = store.stat()
        with closing(sqlite3.connect(registry)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_OPERATION_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch", None,
                        str(store), stat.st_dev, stat.st_ino, 0, prior, None, None, 0))
            db.commit()
        return registry, store, catalog, identity, prior

    def read(self, registry):
        with closing(sqlite3.connect(registry)) as db:
            return db.execute("SELECT * FROM veto_registry_v3").fetchone()

    def prepare(self, registry, store, catalog, identity, prior, revision, amount):
        op = dict(**identity, revision=revision, prior=prior, operation="op"+str(revision))
        receipt = dict(**op, request_digest="a"*64)
        with closing(sqlite3.connect(store, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO obligations VALUES (?)", (amount,))
            _append_receipt_locked(db, catalog, **receipt)
            expected = _financial_state_commitment_locked(db, catalog)
            db.execute("ROLLBACK")
        _prearm_operation(registry, store=store, **op)
        _stage_expected(registry, store=store, expected=expected, **op)
        return op, receipt, expected

    def commit(self, registry, store, catalog, op, receipt, expected, amount):
        fence = _StagedCommitFence(registry, store=store, expected=expected,
                                   expected_catalog=catalog,
                                   trusted_request_digest="a"*64, **op)
        with closing(sqlite3.connect(store, isolation_level=None)) as db:
            snapshots = {
                "obligations": lambda: tuple(db.execute("SELECT amount FROM obligations")),
                "receipts": lambda: _receipt_history_locked(db, catalog),
            }
            with _financial_write(db, snapshots, commit_fence=fence) as tx:
                tx.apply("obligations", db.execute,
                         "INSERT INTO obligations VALUES (?)", (amount,))
                tx.apply("receipts", partial(_append_receipt_locked, db, catalog, **receipt))

    def test_consecutive_commits_and_lost_finalization_ack_preserve_loss(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, store, catalog, identity, prior = self.fixture(directory, journal)
                op, receipt, expected = self.prepare(
                    registry, store, catalog, identity, prior, 0, "5001.00")
                self.commit(registry, store, catalog, op, receipt, expected, "5001.00")
                first = _finalize_committed_operation(
                    registry, store=store, expected_catalog=catalog, expected=expected, **receipt)
                self.assertEqual(first[9:], (1, expected, None, None, 0))
                self.assertEqual(_finalize_committed_operation(
                    registry, store=store, expected_catalog=catalog, expected=expected, **receipt), first)
                op2, receipt2, expected2 = self.prepare(
                    registry, store, catalog, identity, expected, 1, "1000.00")
                self.commit(registry, store, catalog, op2, receipt2, expected2, "1000.00")
                _publish_loss(registry, **identity, token="loss")

                class LostAck:
                    def __init__(self, db):
                        self.db = db
                    def __getattr__(self, name):
                        return getattr(self.db, name)
                    def commit(self):
                        self.db.commit()
                        raise RuntimeError("lost finalization acknowledgement")

                def opened(path):
                    db = _open(path)
                    return LostAck(db) if path == registry else db

                args = dict(store=store, expected_catalog=catalog,
                            expected=expected2, **receipt2)
                with patch("alphora._financial_operation_finalization._open", side_effect=opened):
                    with self.assertRaisesRegex(RuntimeError, "lost finalization"):
                        _finalize_committed_operation(registry, **args)
                final = _finalize_committed_operation(registry, **args)
                self.assertEqual(final, self.read(registry))
                self.assertEqual(final[5], "loss")
                self.assertEqual(final[9:], (2, expected2, None, None, 0))
                with self.assertRaises(ValueError):
                    _finalize_committed_operation(
                        registry, store=store, expected_catalog=catalog, expected=expected, **receipt)
                with closing(sqlite3.connect(store)) as db:
                    self.assertEqual(db.execute("SELECT amount FROM obligations ORDER BY rowid").fetchall(),
                                     [("5001.00",), ("1000.00",)])
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_missing_wrong_and_truncated_receipt_never_clear_pending_or_loss(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, store, catalog, identity, prior = self.fixture(directory, journal)
                op, receipt, expected = self.prepare(
                    registry, store, catalog, identity, prior, 0, "5001.00")
                args = dict(store=store, expected_catalog=catalog, expected=expected, **receipt)
                staged = self.read(registry)
                with self.assertRaises(ValueError):
                    _finalize_committed_operation(registry, **args)
                self.assertEqual(self.read(registry), staged)
                self.commit(registry, store, catalog, op, receipt, expected, "5001.00")
                _publish_loss(registry, **identity, token="loss")
                halted = self.read(registry)
                for bad in (dict(args, request_digest="b"*64), dict(args, epoch="wrong"),
                            dict(args, expected=prior), dict(args, expected_catalog=None)):
                    with self.assertRaises(ValueError):
                        _finalize_committed_operation(registry, **bad)
                    self.assertEqual(self.read(registry), halted)
                # Simulate a same-schema restored prefix (no operational writer).
                with closing(sqlite3.connect(store)) as db:
                    db.execute("DELETE FROM financial_operation_receipts_v1")
                    db.commit()
                with self.assertRaises(ValueError):
                    _finalize_committed_operation(registry, **args)
                self.assertEqual(self.read(registry), halted)

    def test_independent_loss_pin_refuses_restored_registry_without_dml(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, store, catalog, identity, prior = self.fixture(directory, journal)
                op, receipt, expected = self.prepare(
                    registry, store, catalog, identity, prior, 0, "5001.00")
                self.commit(registry, store, catalog, op, receipt, expected, "5001.00")
                args = dict(store=store, expected_catalog=catalog,
                            expected=expected, **receipt)
                pending_copy = Path(directory) / "pending-copy.db"
                finalized_copy = Path(directory) / "finalized-copy.db"
                inode = (registry.stat().st_dev, registry.stat().st_ino)

                def copy(source, target):
                    with closing(sqlite3.connect(source)) as a, closing(sqlite3.connect(target)) as b:
                        a.backup(b)

                copy(registry, pending_copy)
                pending = self.read(registry)
                with self.assertRaises(ValueError):
                    _finalize_committed_operation(registry, required_loss="loss", **args)
                self.assertEqual(self.read(registry), pending)
                _finalize_committed_operation(registry, **args)
                copy(registry, finalized_copy)
                _publish_loss(registry, **identity, token="loss")
                halted = self.read(registry)
                self.assertEqual(_finalize_committed_operation(
                    registry, required_loss="loss", **args), halted)
                with self.assertRaises(ValueError):
                    _finalize_committed_operation(registry, required_loss="wrong", **args)
                self.assertEqual(self.read(registry), halted)
                for snapshot in (pending_copy, finalized_copy):
                    copy(snapshot, registry)
                    self.assertEqual((registry.stat().st_dev, registry.stat().st_ino), inode)
                    restored = self.read(registry)
                    self.assertIsNone(restored[5])
                    with self.assertRaises(ValueError):
                        _finalize_committed_operation(registry, required_loss="loss", **args)
                    self.assertEqual(self.read(registry), restored)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    with closing(sqlite3.connect(store)) as db:
                        self.assertEqual(db.execute("SELECT amount FROM obligations").fetchall(),
                                         [("5001.00",)])
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_matching_digest_cannot_commit_missing_or_misidentified_receipt(self):
        # Deliberately stage the digest of an invalid successor. Exact digest
        # equality is necessary, but cannot substitute for receipt semantics.
        for journal in ("DELETE", "WAL"):
            for defect in ("missing", "wrong_operation", "wrong_epoch", "wrong_prior", "wrong_request"):
                with self.subTest(journal=journal, defect=defect), tempfile.TemporaryDirectory() as directory:
                    registry, store, catalog, identity, prior = self.fixture(directory, journal)
                    op = dict(**identity, revision=0, prior=prior, operation="op0")
                    receipt = dict(**op, request_digest="a"*64)
                    if defect == "wrong_operation":
                        receipt["operation"] = "other"
                    elif defect == "wrong_epoch":
                        receipt["epoch"] = "other"
                    elif defect == "wrong_prior":
                        receipt["prior"] = "b"*64
                    elif defect == "wrong_request":
                        receipt["request_digest"] = "b"*64
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("INSERT INTO obligations VALUES ('5001.00')")
                        if defect != "missing":
                            _append_receipt_locked(db, catalog, **receipt)
                        expected = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                        _prearm_operation(registry, store=store, **op)
                        _stage_expected(registry, store=store, expected=expected, **op)
                        staged = self.read(registry)
                        fence = _StagedCommitFence(registry, store=store, expected=expected,
                                                   expected_catalog=catalog,
                                   trusted_request_digest="a"*64, **op)
                        # A missing independent request must fail before callbacks.
                        missing_pin = _StagedCommitFence(registry, store=store, expected=expected,
                                                         expected_catalog=catalog, **op)
                        def forbidden():
                            self.fail("missing trusted request reached callback")
                        with self.assertRaises(ValueError):
                            with _financial_write(db, {"obligations": forbidden},
                                                  commit_fence=missing_pin):
                                self.fail("missing trusted request admitted")
                        reads = {"obligations": lambda: tuple(db.execute("SELECT amount FROM obligations")),
                                 "receipts": lambda: _receipt_history_locked(db, catalog)}
                        with self.assertRaises(ValueError):
                            with _financial_write(db, reads, commit_fence=fence) as tx:
                                tx.apply("obligations", db.execute,
                                         "INSERT INTO obligations VALUES ('5001.00')")
                                if defect != "missing":
                                    tx.apply("receipts", partial(_append_receipt_locked, db, catalog, **receipt))
                                self.assertEqual(tx.check(_financial_state_commitment_locked,
                                                          db, catalog), expected)
                        self.assertFalse(db.in_transaction)
                    self.assertEqual(self.read(registry), staged)
                    with closing(sqlite3.connect(store, isolation_level=None)) as cold:
                        cold.execute("BEGIN")
                        self.assertEqual(_financial_state_commitment_locked(cold, catalog), prior)
                        self.assertEqual(_receipt_history_locked(cold, catalog), ())
                        self.assertEqual(cold.execute("SELECT amount FROM obligations").fetchall(), [])
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                        cold.execute("ROLLBACK")

    def test_finalization_uses_registered_identity_before_financial_read(self):
        from alphora._financial_connection_policy import _open_enrolled_financial_connection
        target = "alphora._financial_operation_finalization"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, store, catalog, identity, prior = self.fixture(directory, journal)
                op, receipt, expected = self.prepare(
                    registry, store, catalog, identity, prior, 0, "5001.00")
                self.commit(registry, store, catalog, op, receipt, expected, "5001.00")
                args = dict(store=store, expected_catalog=catalog,
                            expected=expected, **receipt)
                pin = self.read(registry)
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3 SET financial_inode=?",
                               (pin[8] + 1,))
                    db.commit()
                mismatched = self.read(registry)
                with patch(target + "._open_enrolled_financial_connection") as opening:
                    with self.assertRaises(ValueError):
                        _finalize_committed_operation(registry, **args)
                    opening.assert_not_called()
                self.assertEqual(self.read(registry), mismatched)
                # Restore synthetic fixture identity, not operational recovery.
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3 SET financial_inode=?", (pin[8],))
                    db.commit()
                with patch(target + "._open_enrolled_financial_connection",
                           wraps=_open_enrolled_financial_connection) as opening:
                    final = _finalize_committed_operation(registry, **args)
                    opening.assert_called_once_with(str(store), device=pin[7], inode=pin[8])
                self.assertEqual(final[9:], (1, expected, None, None, 0))
                self.assertEqual(final, self.read(registry))
                with closing(sqlite3.connect(store)) as db:
                    self.assertEqual(db.execute("SELECT amount FROM obligations").fetchall(),
                                     [("5001.00",)])

    def test_replacement_after_registry_pin_refuses_identical_financial_copy(self):
        # Exercise the actual factory at the boundary after preliminary
        # enrollment read, not just an intentionally incorrect registry pin.
        from alphora._financial_connection_policy import (
            FinancialConnectionPolicyError, _open_enrolled_financial_connection,
        )
        target = "alphora._financial_operation_finalization"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, store, catalog, identity, prior = self.fixture(directory, journal)
                op, receipt, expected = self.prepare(
                    registry, store, catalog, identity, prior, 0, "5001.00")
                self.commit(registry, store, catalog, op, receipt, expected, "5001.00")
                pending = self.read(registry)
                replacement = Path(directory) / "replacement.db"
                original = Path(directory) / "original.db"
                with closing(sqlite3.connect(store)) as source, closing(sqlite3.connect(replacement)) as copy:
                    source.backup(copy)
                # Confirm the replacement has matching logical evidence but
                # a distinct filesystem identity before injecting the swap.
                with closing(sqlite3.connect(replacement, isolation_level=None)) as db:
                    db.execute("BEGIN")
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), expected)
                    self.assertEqual(len(_receipt_history_locked(db, catalog)), 1)
                self.assertNotEqual(replacement.stat().st_ino, pending[8])

                def swap_before_open(path, *, device, inode):
                    self.assertEqual((path, device, inode),
                                     (str(store), pending[7], pending[8]))
                    store.replace(original)
                    replacement.replace(store)
                    return _open_enrolled_financial_connection(
                        path, device=device, inode=inode)

                args = dict(store=store, expected_catalog=catalog, expected=expected, **receipt)
                with patch(target + "._open_enrolled_financial_connection",
                           side_effect=swap_before_open) as opening:
                    with self.assertRaisesRegex(FinancialConnectionPolicyError,
                                                "^FINANCIAL_OWNER_STORE_UNVERIFIED$"):
                        _finalize_committed_operation(registry, **args)
                    opening.assert_called_once()
                self.assertEqual(self.read(registry), pending)
                self.assertEqual(original.stat().st_ino, pending[8])
                self.assertNotEqual(store.stat().st_ino, pending[8])
                for candidate in (original, store):
                    with closing(sqlite3.connect(candidate, isolation_level=None)) as db:
                        db.execute("BEGIN")
                        self.assertEqual(_financial_state_commitment_locked(db, catalog), expected)
                        self.assertEqual(db.execute("SELECT amount FROM obligations").fetchall(),
                                         [("5001.00",)])
                        self.assertEqual(len(_receipt_history_locked(db, catalog)), 1)
