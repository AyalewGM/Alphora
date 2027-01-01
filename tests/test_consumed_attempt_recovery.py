"""Backend implementation regressions for the restricted V3 fence.

Synthetic offline SQLite only; does not activate the OMS or establish runtime
admission authority, authenticated enrollment or power-loss durability.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from alphora import _financial_operation_registry as registry_module
from alphora._financial_transaction import _financial_write
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked


IDENTITY = dict(portfolio="portfolio", authority="authority", epoch="epoch")
EXPECTED = "b" * 64


def operation(directory):
    return dict(**IDENTITY, store=Path(directory) / "financial.db",
                revision=0, prior="a" * 64, operation="op")


def attempt(directory, bound=False):
    op = operation(directory)
    registry = Path(directory) / "registry.db"
    with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
        expected = EXPECTED
        options = {}
        if bound:
            # Fixture-only authority: use the independently staged test digests.
            # Runtime authentication and enrollment are deliberately not modeled.
            with closing(sqlite3.connect(registry)) as witness:
                op["prior"], expected = witness.execute(
                    "SELECT commitment, expected FROM veto_registry_v3").fetchone()
            options["expected_catalog"] = _catalog(db)
        fence = registry_module._StagedCommitFence(
            registry, **op, expected=expected, **options)
        snapshot = lambda: tuple(db.execute("SELECT cents FROM evidence"))
        with _financial_write(db, {"evidence": snapshot}, commit_fence=fence) as tx:
            tx.apply("evidence", db.execute, "INSERT INTO evidence VALUES (500100)")


# Run the actual common writer in a separate process; terminate immediately
# after the actual durable consume transition, before the fence reacquires.
CRASH_CHILD = """
import os
import sys
from pathlib import Path
from contextlib import closing
import sqlite3
from unittest.mock import patch
from alphora import _financial_operation_registry as m
from alphora._financial_transaction import _financial_write
from alphora._financial_preflight import _catalog

directory = Path(sys.argv[1])
bound = sys.argv[2] == "bound"
financial = directory / "financial.db"
registry = directory / "registry.db"
original = m._transition
def crash_after_consume(*args, **kwargs):
    row = original(*args, **kwargs)
    if row[13] != 1 or row[5] is not None:
        raise AssertionError("not at consumption boundary")
    os._exit(73)
with patch.object(m, "_transition", side_effect=crash_after_consume):
    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
        prior, expected, options = "a"*64, "b"*64, {}
        if bound:
            with closing(sqlite3.connect(registry)) as witness:
                prior, expected = witness.execute(
                    "SELECT commitment, expected FROM veto_registry_v3").fetchone()
            options["expected_catalog"] = _catalog(db)
        fence = m._StagedCommitFence(registry, portfolio="portfolio",
            authority="authority", epoch="epoch", store=financial, revision=0,
            prior=prior, operation="op", expected=expected, **options)
        snapshot = lambda: tuple(db.execute("SELECT cents FROM evidence"))
        with _financial_write(db, {"evidence": snapshot}, commit_fence=fence) as tx:
            tx.apply("evidence", db.execute, "INSERT INTO evidence VALUES (500100)")
raise AssertionError("crash hook did not run")
"""


class ConsumedAttemptRecoveryTests(unittest.TestCase):
    bound = False

    def fixture(self, directory, journal):
        root = Path(directory)
        authority, financial, registry = (
            root / "authority.db", root / "financial.db", root / "registry.db")
        with closing(sqlite3.connect(authority)) as db:
            db.execute("CREATE TABLE evidence (value TEXT)")
            db.commit()
        with closing(sqlite3.connect(financial)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                             (journal.lower(),))
            db.execute("CREATE TABLE evidence (cents INTEGER NOT NULL)")
            db.execute("INSERT INTO evidence VALUES (500100)")
            db.commit()
        prior, expected = "a"*64, EXPECTED
        if self.bound:
            with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                catalog = _catalog(db)
                db.execute("BEGIN IMMEDIATE")
                prior = _financial_state_commitment_locked(db, catalog)
                db.execute("INSERT INTO evidence VALUES (500100)")
                expected = _financial_state_commitment_locked(db, catalog)
                db.execute("ROLLBACK")
                self.assertNotEqual(prior, expected)
        stat = financial.stat()
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                             (journal.lower(),))
            db.execute(registry_module._OPERATION_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch", None,
                        str(financial), stat.st_dev, stat.st_ino, 0, prior, None, None, 0))
            db.commit()
        op = operation(directory)
        op["prior"] = prior
        registry_module._prearm_operation(registry, **op)
        return registry_module._stage_expected(registry, **op, expected=expected)

    def assert_cold(self, directory, staged, loss=None):
        root = Path(directory)
        with closing(sqlite3.connect(root / "registry.db")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            row = db.execute("SELECT * FROM veto_registry_v3").fetchone()
        self.assertEqual(row, staged[:5] + (loss,) + staged[6:13] + (1,))
        with closing(sqlite3.connect(root / "financial.db", isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if self.bound:
                    # integrity_check opens SQLite's temp schema. Capture the
                    # strict main-only commitment first, on the same snapshot.
                    catalog = _catalog(db)
                    self.assertEqual(_financial_state_commitment_locked(db, catalog),
                                     staged[10])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(db.execute("SELECT cents FROM evidence").fetchall(),
                                 [(500100,)])
            finally:
                db.execute("ROLLBACK")

    def assert_replay_refused(self, directory, staged, loss=None):
        with self.assertRaises(ValueError):
            attempt(directory, bound=self.bound)
        self.assert_cold(directory, staged, loss)

    def test_loss_between_consumption_and_fence_reacquisition(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                staged = self.fixture(directory, journal)
                original = registry_module._transition
                registry = Path(directory) / "registry.db"
                def publish_after_consume(*args, **kwargs):
                    row = original(*args, **kwargs)
                    if row[13] == 1 and row[5] is None:
                        registry_module._publish_loss(registry, **IDENTITY, token="loss")
                    return row
                with patch.object(registry_module, "_transition",
                                  side_effect=publish_after_consume):
                    with self.assertRaises(ValueError):
                        attempt(directory, bound=self.bound)
                self.assert_cold(directory, staged, "loss")
                self.assert_replay_refused(directory, staged, "loss")

    def test_lost_consumption_acknowledgement_is_recovery_only(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                staged = self.fixture(directory, journal)
                original = registry_module._transition
                def lose_ack(*args, **kwargs):
                    row = original(*args, **kwargs)
                    self.assertEqual(row[13], 1)
                    raise OSError("injected consumed-transition acknowledgement loss")
                with patch.object(registry_module, "_transition", side_effect=lose_ack):
                    with self.assertRaisesRegex(OSError, "acknowledgement loss"):
                        attempt(directory, bound=self.bound)
                self.assert_cold(directory, staged)
                self.assert_replay_refused(directory, staged)
                registry_module._publish_loss(Path(directory) / "registry.db",
                                              **IDENTITY, token="loss")
                self.assert_cold(directory, staged, "loss")

    def test_process_exit_after_durable_consume_before_financial_commit(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                staged = self.fixture(directory, journal)
                result = subprocess.run(
                    [sys.executable, "-c", CRASH_CHILD, directory,
                     "bound" if self.bound else "unbound"],
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.assert_cold(directory, staged)
                self.assert_replay_refused(directory, staged)
                registry_module._publish_loss(Path(directory) / "registry.db",
                                              **IDENTITY, token="loss")
                self.assert_cold(directory, staged, "loss")


class BoundConsumedAttemptRecoveryTests(ConsumedAttemptRecoveryTests):
    """Repeat all interruption cases with actual financial-state commitments."""
    bound = True



# Receipt-bearing operations must retain evidence even when the financial
# balance is unchanged. These tests exercise the existing restricted seam,
# not authenticated runtime admission or external rollback resistance.
class ReceiptBoundRecoveryTests(unittest.TestCase):
    def fixture(self, directory, journal):
        from alphora._financial_operation_receipt import _RECEIPT_DDL, _append_receipt_locked
        root = Path(directory)
        op = operation(directory)
        authority, financial, registry = (root / "authority.db", op["store"],
                                          root / "registry.db")
        with closing(sqlite3.connect(authority)) as db:
            db.execute("CREATE TABLE evidence (value TEXT)")
            db.commit()
        with closing(sqlite3.connect(financial, isolation_level=None)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                             (journal.lower(),))
            db.execute("CREATE TABLE evidence (cents INTEGER NOT NULL)")
            db.execute("INSERT INTO evidence VALUES (500100)")
            db.execute(_RECEIPT_DDL)
            catalog = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            op["prior"] = _financial_state_commitment_locked(db, catalog)
            receipt_args = {k: v for k, v in op.items() if k != "store"}
            receipt_args["request_digest"] = "c"*64
            receipt = _append_receipt_locked(db, catalog, **receipt_args)
            expected = _financial_state_commitment_locked(db, catalog)
            self.assertNotEqual(expected, op["prior"])
            db.execute("ROLLBACK")
        stat = financial.stat()
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                             (journal.lower(),))
            db.execute(registry_module._OPERATION_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch", None,
                        str(financial), stat.st_dev, stat.st_ino, 0, op["prior"],
                        None, None, 0))
            db.commit()
        registry_module._prearm_operation(registry, **op)
        staged = registry_module._stage_expected(registry, **op, expected=expected)
        return registry, op, catalog, receipt_args, receipt, staged

    def apply(self, db, fixture):
        from functools import partial
        from alphora._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
        registry, op, catalog, args, receipt, staged = fixture
        fence = registry_module._StagedCommitFence(
            registry, **op, expected=staged[12], expected_catalog=catalog,
            trusted_request_digest=args["request_digest"])
        snapshots = {"evidence": lambda: tuple(db.execute("SELECT cents FROM evidence")),
                     "receipts": lambda: _receipt_history_locked(db, catalog)}
        with _financial_write(db, snapshots, commit_fence=fence) as tx:
            self.assertEqual(tx.apply("receipts", partial(_append_receipt_locked,
                                                         db, catalog, **args)), receipt)

    def assert_evidence(self, fixture, committed, loss=None):
        from alphora._financial_operation_receipt import _receipt_history_locked
        registry, op, catalog, args, receipt, staged = fixture
        with closing(sqlite3.connect(registry)) as witness:
            self.assertEqual(witness.execute("SELECT * FROM veto_registry_v3").fetchone(),
                             staged[:5] + (loss,) + staged[6:13] + (1,))
            self.assertEqual(witness.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(_receipt_history_locked(db, catalog),
                             (receipt,) if committed else ())
            self.assertEqual(_financial_state_commitment_locked(db, catalog),
                             staged[12] if committed else staged[10])
            self.assertEqual(db.execute("SELECT cents FROM evidence").fetchall(), [(500100,)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            db.execute("ROLLBACK")

    def test_receipt_only_commit_lost_ack_is_not_replayable(self):
        class LostCommitAck(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql == "COMMIT":
                    raise OSError("injected financial COMMIT acknowledgement loss")
                return result
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, *_ = fixture
                with closing(sqlite3.connect(op["store"], isolation_level=None,
                                             factory=LostCommitAck)) as db:
                    with self.assertRaisesRegex(OSError, "COMMIT acknowledgement loss"):
                        self.apply(db, fixture)
                    self.assertFalse(db.in_transaction)
                self.assert_evidence(fixture, committed=True)
                # Fresh fence before and after LOSS must not execute again.
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    with self.assertRaises(ValueError):
                        self.apply(db, fixture)
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    with self.assertRaises(ValueError):
                        self.apply(db, fixture)
                self.assert_evidence(fixture, committed=True, loss="loss")

    def test_receipt_only_loss_after_consume_rolls_back_receipt(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, *_ = fixture
                original = registry_module._transition
                def publish(*args, **kwargs):
                    row = original(*args, **kwargs)
                    if row[13] == 1 and row[5] is None:
                        registry_module._publish_loss(registry, **IDENTITY, token="loss")
                    return row
                with patch.object(registry_module, "_transition", side_effect=publish):
                    with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                        with self.assertRaises(ValueError):
                            self.apply(db, fixture)
                self.assert_evidence(fixture, committed=False, loss="loss")
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    with self.assertRaises(ValueError):
                        self.apply(db, fixture)
                self.assert_evidence(fixture, committed=False, loss="loss")

    def test_restored_receipt_prefix_differs_from_staged_successor(self):
        # Deliberately restore a prior receipt prefix in a synthetic fixture.
        # It is structurally valid, but cannot match the independently staged
        # successor. Future protected finalization must enforce this comparison.
        from alphora._financial_operation_receipt import _receipt_history_locked
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, catalog, args, receipt, staged = fixture
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    self.apply(db, fixture)
                self.assert_evidence(fixture, committed=True)
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM financial_operation_receipts_v1")
                    db.execute("COMMIT")
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_receipt_history_locked(db, catalog), ())
                    actual = _financial_state_commitment_locked(db, catalog)
                    self.assertEqual(actual, staged[10])
                    self.assertNotEqual(actual, staged[12])
                    db.execute("ROLLBACK")
                    with self.assertRaises(ValueError):
                        self.apply(db, fixture)
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                self.assert_evidence(fixture, committed=False, loss="loss")


    def test_receipt_only_lost_financial_ack_finalizes_without_reexecution(self):
        from alphora._financial_operation_finalization import _finalize_committed_operation
        from alphora._financial_operation_receipt import _receipt_history_locked

        class LostCommitAck(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql == "COMMIT":
                    raise OSError("lost financial COMMIT acknowledgement")
                return result

        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, catalog, args, receipt, staged = fixture
                with closing(sqlite3.connect(op["store"], isolation_level=None,
                                             factory=LostCommitAck)) as db:
                    with self.assertRaisesRegex(OSError, "lost financial COMMIT"):
                        self.apply(db, fixture)
                    self.assertFalse(db.in_transaction)
                self.assert_evidence(fixture, committed=True)
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                final_args = dict(store=op["store"], expected_catalog=catalog,
                                  expected=staged[12], **args)
                final = _finalize_committed_operation(registry, **final_args)
                self.assertEqual(final, staged[:5] + ("loss",) + staged[6:9] +
                                 (1, staged[12], None, None, 0))
                self.assertEqual(_finalize_committed_operation(registry, **final_args), final)
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    with self.assertRaises(ValueError):
                        self.apply(db, fixture)
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_receipt_history_locked(db, catalog), (receipt,))
                    self.assertEqual(_financial_state_commitment_locked(db, catalog),
                                     staged[12])
                    self.assertEqual(db.execute("SELECT cents FROM evidence").fetchall(),
                                     [(500100,)])
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    db.execute("ROLLBACK")
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     final)

    def test_registry_only_restore_requires_external_loss_witness(self):
        """Characterization, NOT acceptance of stale registry recovery.

        A valid same-inode registry backup can lose a later LOSS without
        changing the financial successor. The restricted finalizer has no
        authenticated external LOSS witness. Never use its return as admission.
        A future protected owner must reject/quarantine this restore.
        """
        from alphora._financial_operation_finalization import _finalize_committed_operation

        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, catalog, args, receipt, staged = fixture
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    self.apply(db, fixture)
                final_args = dict(store=op["store"], expected_catalog=catalog,
                                  expected=staged[12], **args)
                finalized = _finalize_committed_operation(registry, **final_args)
                self.assertIsNone(finalized[5])
                backup = Path(directory) / "prior_registry.db"
                with closing(sqlite3.connect(registry)) as db, closing(
                        sqlite3.connect(backup)) as saved:
                    db.backup(saved)
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                with closing(sqlite3.connect(registry)) as db:
                    pinned_halted = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                self.assertEqual(pinned_halted[5], "loss")
                self.assertEqual(pinned_halted[9:], finalized[9:])
                identity = (registry.stat().st_dev, registry.stat().st_ino)
                with closing(sqlite3.connect(backup)) as saved, closing(
                        sqlite3.connect(registry)) as db:
                    saved.backup(db)
                self.assertEqual((registry.stat().st_dev, registry.stat().st_ino), identity)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     finalized)
                # The independently retained fixture LOSS differs even though
                # all financial revision/commitment/receipt evidence matches.
                # Rejection is allowed; if the restricted seam returns, the
                # stale result cannot be used as authenticated admission.
                try:
                    observed = _finalize_committed_operation(registry, **final_args)
                except ValueError:
                    pass
                else:
                    self.assertEqual(observed[9:], pinned_halted[9:])
                    if observed[5] != pinned_halted[5]:
                        self.assertEqual(observed, finalized)
                        self.assertIsNotNone(pinned_halted[5])
                    else:
                        self.assertEqual(observed[5], "loss")
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_financial_state_commitment_locked(db, catalog),
                                     staged[12])
                    self.assertEqual(db.execute("SELECT cents FROM evidence").fetchall(),
                                     [(500100,)])
                    db.execute("ROLLBACK")



    def test_pinned_loss_cold_readback_rejects_registry_only_restore(self):
        """Actual finalizer must reject a LOSS regression between its reads.

        The retained token is synthetic independently supplied evidence; this
        does not establish a production witness or operational authorization.
        """
        from alphora import _financial_operation_finalization as finalizer
        from alphora._financial_operation_receipt import _receipt_history_locked

        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                fixture = self.fixture(directory, journal)
                registry, op, catalog, args, receipt, staged = fixture
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    self.apply(db, fixture)
                final_args = dict(store=op["store"], expected_catalog=catalog,
                                  expected=staged[12], **args)

                def read_registry():
                    with closing(sqlite3.connect(registry)) as db:
                        return db.execute("SELECT * FROM veto_registry_v3").fetchone()

                # A known LOSS must not permit finalizing a registry missing it.
                pending = read_registry()
                for bad_pin in ("loss", "", "bad token"):
                    with self.assertRaises(ValueError):
                        finalizer._finalize_committed_operation(
                            registry, required_loss=bad_pin, **final_args)
                    self.assertEqual(read_registry(), pending)
                # No pin is characterization only, never authority to admit.
                finalized = finalizer._finalize_committed_operation(registry, **final_args)
                backup = Path(directory) / "pre_loss_finalized.db"
                with closing(sqlite3.connect(registry)) as db, closing(
                        sqlite3.connect(backup)) as saved:
                    db.backup(saved)
                registry_module._publish_loss(registry, **IDENTITY, token="loss")
                halted = read_registry()
                self.assertEqual(halted[5], "loss")
                self.assertEqual(finalizer._finalize_committed_operation(
                    registry, required_loss="loss", **final_args), halted)
                with self.assertRaises(ValueError):
                    finalizer._finalize_committed_operation(
                        registry, required_loss="other", **final_args)
                self.assertEqual(read_registry(), halted)
                inode = (registry.stat().st_dev, registry.stat().st_ino)
                original_open = finalizer._open
                registry_opens = []

                def restore_at_cold_open(path):
                    if Path(path) == registry:
                        registry_opens.append(path)
                        if len(registry_opens) == 2:
                            with closing(sqlite3.connect(backup)) as saved, closing(
                                    sqlite3.connect(registry)) as db:
                                saved.backup(db)
                    return original_open(path)

                # First locked observation is halted; only cold readback
                # sees the rollback. Revision and financial receipt still match.
                with patch.object(finalizer, "_open", side_effect=restore_at_cold_open):
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_OPERATION_FINALIZATION_UNVERIFIED"):
                        finalizer._finalize_committed_operation(
                            registry, required_loss="loss", **final_args)
                self.assertEqual(len(registry_opens), 2)
                self.assertEqual((registry.stat().st_dev, registry.stat().st_ino), inode)
                self.assertEqual(read_registry(), finalized)
                # A fresh call after restart with the retained pin still fails.
                with self.assertRaises(ValueError):
                    finalizer._finalize_committed_operation(
                        registry, required_loss="loss", **final_args)
                self.assertEqual(read_registry(), finalized)
                with closing(sqlite3.connect(op["store"], isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_receipt_history_locked(db, catalog), (receipt,))
                    self.assertEqual(_financial_state_commitment_locked(db, catalog),
                                     staged[12])
                    self.assertEqual(db.execute("SELECT cents FROM evidence").fetchall(),
                                     [(500100,)])
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    db.execute("ROLLBACK")


if __name__ == "__main__":
    unittest.main()
