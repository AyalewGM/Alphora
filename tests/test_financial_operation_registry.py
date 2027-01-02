"""Restricted V3 registry regressions, not runtime acceptance."""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest

from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _prearm_operation, _stage_expected, _publish_loss,
    _publish_pinned_loss,
    _StagedCommitFence,
)
from alphora._financial_transaction import _financial_write, FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked


class FinancialOperationRegistryTests(unittest.TestCase):
    def fixture(self, directory, journal):
        registry, authority, financial = (Path(directory) / name for name in
                                         ("registry.db", "authority.db", "financial.db"))
        for path in (authority, financial):
            with closing(sqlite3.connect(path)) as db:
                if path == authority:
                    db.execute(_REGISTERED_DDL)
                    db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                else:
                    db.execute("CREATE TABLE evidence (value TEXT)")
                db.commit()
        stat = financial.stat()
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                             journal.lower())
            db.execute(_OPERATION_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch", None,
                        str(financial), stat.st_dev, stat.st_ino, 0, "a"*64, None, None, 0))
            db.commit()
        identity = dict(portfolio="portfolio", authority="authority", epoch="epoch")
        op = dict(**identity, store=financial, revision=0, prior="a"*64, operation="op")
        return registry, financial, identity, op

    def read(self, registry):
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            return db.execute("SELECT * FROM veto_registry_v3").fetchone()


    def test_pinned_loss_busy_retry_preserves_pending_and_denies_distinct_intent(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, financial, identity, op = self.fixture(directory, journal)
                pin = self.read(registry)
                _prearm_operation(registry, **op)
                staged = _stage_expected(registry, **op, expected="b"*64)
                with closing(sqlite3.connect(registry, isolation_level=None)) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(sqlite3.OperationalError) as error:
                        _publish_pinned_loss(registry, expected_row=pin, token="loss")
                    self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    blocker.execute("ROLLBACK")
                # A blocked write is not a published LOSS. The previously
                # durable pending operation is unchanged and a different
                # intent cannot claim it while publication is unresolved.
                self.assertEqual(self.read(registry), staged)
                with self.assertRaises(ValueError):
                    _prearm_operation(registry, **dict(op, operation="other"))
                with closing(sqlite3.connect(financial, isolation_level=None)) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    # Registry-only publication must not wait on or inspect
                    # the locked financial store. The test explicitly retries;
                    # no runtime retry or authenticated monitor is implied.
                    halted = _publish_pinned_loss(registry, expected_row=pin, token="loss")
                    self.assertEqual(halted, staged[:5] + ("loss",) + staged[6:])
                    self.assertEqual(
                        _publish_pinned_loss(registry, expected_row=pin, token="loss"),
                        halted)
                    blocker.execute("ROLLBACK")
                with self.assertRaises(ValueError):
                    _publish_pinned_loss(registry, expected_row=pin, token="other")
                with self.assertRaises(ValueError):
                    _prearm_operation(registry, **dict(op, operation="other"))
                self.assertEqual(self.read(registry), halted)
                with closing(sqlite3.connect(financial)) as db:
                    self.assertEqual(db.execute("SELECT * FROM evidence").fetchall(), [])

    def test_pinned_loss_rejects_conflicting_enrollment_and_revision(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, financial, identity, op = self.fixture(directory, journal)
                pin = self.read(registry)
                for wrong in (
                        pin[:3] + (str(financial),) + pin[4:],
                        pin[:9] + (1,) + pin[10:],
                        pin[:10] + ("c"*64,) + pin[11:]):
                    with self.assertRaises(ValueError):
                        _publish_pinned_loss(registry, expected_row=wrong, token="loss")
                self.assertEqual(self.read(registry), pin)
                # A real observation remains a veto after a later revision
                # within the same independently enrolled epoch.
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3 SET revision=1, commitment=?",
                               ("b"*64,))
                    db.commit()
                advanced = self.read(registry)
                financial.unlink()
                halted = _publish_pinned_loss(registry, expected_row=pin, token="loss")
                self.assertEqual(halted, advanced[:5] + ("loss",) + advanced[6:])
                self.assertEqual(self.read(registry), halted)

    def test_pending_staging_and_loss_are_one_way(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, _, identity, op = self.fixture(directory, journal)
                pending = _prearm_operation(registry, **op)
                self.assertEqual(self.read(registry), pending)
                self.assertEqual(pending[9:], (0, "a"*64, "op", None, 0))
                for wrong in (op, dict(op, operation="other")):
                    with self.assertRaises(ValueError):
                        _prearm_operation(registry, **wrong)
                for wrong in (dict(op, operation="other"), dict(op, revision=1),
                              dict(op, prior="b"*64), dict(op, store=None)):
                    with self.assertRaises(ValueError):
                        _stage_expected(registry, **wrong, expected="c"*64)
                with self.assertRaises(ValueError):
                    _stage_expected(registry, **op, expected="a"*64)
                self.assertEqual(self.read(registry), pending)
                staged = _stage_expected(registry, **op, expected="b"*64)
                self.assertEqual(self.read(registry), staged)
                for digest in ("b"*64, "c"*64):
                    with self.assertRaises(ValueError):
                        _stage_expected(registry, **op, expected=digest)
                halted = _publish_loss(registry, **identity, token="loss")
                self.assertEqual(halted[5], "loss")
                self.assertEqual(halted[9:], staged[9:])
                self.assertEqual(self.read(registry), halted)
                with self.assertRaises(ValueError):
                    _prearm_operation(registry, **op)
                with self.assertRaises(ValueError):
                    _publish_loss(registry, **identity, token="other")
                self.assertEqual(self.read(registry), halted)

    def test_substitution_is_not_enrollment_and_loss_survives_absence(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, financial, identity, op = self.fixture(directory, journal)
                original = self.read(registry)
                substitute = financial.with_name("substitute.db")
                substitute.write_bytes(financial.read_bytes())
                for wrong in (dict(op, store=substitute), dict(op, epoch="other"),
                              dict(op, prior="b"*64), dict(op, revision=1),
                              dict(op, store=None)):
                    with self.assertRaises(ValueError):
                        _prearm_operation(registry, **wrong)
                os.replace(substitute, financial)
                with self.assertRaises(ValueError):
                    _prearm_operation(registry, **op)
                self.assertEqual(self.read(registry), original)
                missing = registry.with_name("missing.db")
                with self.assertRaises((ValueError, OSError, sqlite3.Error)):
                    _prearm_operation(missing, **op)
                self.assertFalse(missing.exists())
                financial.unlink()
                halted = _publish_loss(registry, **identity, token="loss")
                self.assertEqual(halted[5], "loss")
                self.assertEqual(self.read(registry), halted)

    def test_nonfile_authority_denies_prearm_and_stage_but_not_loss(self):
        for journal in ("DELETE", "WAL"):
            for stage in ("prearm", "expected"):
                with (self.subTest(journal=journal, stage=stage),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, identity, op = self.fixture(directory, journal)
                    if stage == "expected":
                        _prearm_operation(registry, **op)
                    original = self.read(registry)
                    authority = financial.with_name("authority.db")
                    authority.unlink()
                    authority.mkdir()
                    with self.assertRaises(ValueError):
                        if stage == "prearm":
                            _prearm_operation(registry, **op)
                        else:
                            _stage_expected(registry, **op, expected="b"*64)
                    self.assertEqual(self.read(registry), original)
                    authority.rmdir()
                    with self.assertRaises((ValueError, OSError)):
                        if stage == "prearm":
                            _prearm_operation(registry, **op)
                        else:
                            _stage_expected(registry, **op, expected="b"*64)
                    self.assertEqual(self.read(registry), original)
                    halted = _publish_loss(registry, **identity, token="loss")
                    self.assertEqual(halted[5], "loss")
                    self.assertEqual(halted[9:], original[9:])
                    self.assertEqual(self.read(registry), halted)


    def test_revision_exhaustion_blocks_new_work_but_preserves_loss(self):
        maximum = 2**63 - 1
        for journal in ("DELETE", "WAL"):
            for pending in (None, "op"):
                with (self.subTest(journal=journal, pending=pending),
                      tempfile.TemporaryDirectory() as directory):
                    registry, _, identity, op = self.fixture(directory, journal)
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("UPDATE veto_registry_v3 SET revision=?, operation=?",
                                   (maximum, pending))
                        db.commit()
                    original = self.read(registry)
                    exhausted = dict(op, revision=maximum)
                    with self.assertRaises(ValueError):
                        _prearm_operation(registry, **exhausted)
                    with self.assertRaises(ValueError):
                        _stage_expected(registry, **exhausted, expected="b"*64)
                    self.assertEqual(self.read(registry), original)
                    halted = _publish_loss(registry, **identity, token="loss")
                    self.assertEqual(halted[5], "loss")
                    self.assertEqual(halted[9:], original[9:])
                    self.assertEqual(self.read(registry), halted)
            with (self.subTest(journal=journal, boundary="last"),
                  tempfile.TemporaryDirectory() as directory):
                registry, _, _, op = self.fixture(directory, journal)
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3 SET revision=?", (maximum-1,))
                    db.commit()
                last = dict(op, revision=maximum-1)
                _prearm_operation(registry, **last)
                staged = _stage_expected(registry, **last, expected="b"*64)
                self.assertEqual(staged[9:], (maximum-1, "a"*64, "op", "b"*64, 0))


    def test_staged_commit_fence_orders_loss_and_preserves_pending(self):
        for journal in ("DELETE", "WAL"):
            for loss_first in (True, False):
                with (self.subTest(journal=journal, loss_first=loss_first),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, identity, op = self.fixture(directory, journal)
                    _prearm_operation(registry, **op)
                    staged = _stage_expected(registry, **op, expected="b"*64)
                    if loss_first:
                        _publish_loss(registry, **identity, token="loss")
                    fence = _StagedCommitFence(registry, **op, expected="b"*64)
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                                         journal.lower())
                        snapshot = lambda: tuple(db.execute("SELECT value FROM evidence"))

                        def attempt():
                            with _financial_write(db, {"evidence": snapshot},
                                                  commit_fence=fence) as tx:
                                tx.apply("evidence", db.execute,
                                         "INSERT INTO evidence VALUES ('obligation')")

                        if loss_first:
                            changes = db.total_changes
                            with self.assertRaises(ValueError):
                                with _financial_write(db, {"evidence": snapshot},
                                                      commit_fence=fence):
                                    self.fail("persisted LOSS reached financial callback")
                            self.assertEqual(db.total_changes, changes)
                            self.assertEqual(snapshot(), ())
                        else:
                            attempt()
                            self.assertEqual(snapshot(), (("obligation",),))
                            _publish_loss(registry, **identity, token="loss")
                        self.assertFalse(db.in_transaction)
                        with self.assertRaises(ValueError):
                            attempt()
                        self.assertFalse(db.in_transaction)
                    with closing(sqlite3.connect(financial)) as cold:
                        self.assertEqual(cold.execute("SELECT value FROM evidence").fetchall(),
                                         [] if loss_first else [("obligation",)])
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    halted = self.read(registry)
                    self.assertEqual(halted[5], "loss")
                    self.assertEqual(halted[9:13], staged[9:13])
                    self.assertEqual(halted[13], 0 if loss_first else 1)

    def test_fence_holds_same_registry_writer_lock_and_rejects_wrong_store(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, financial, identity, op = self.fixture(directory, journal)
                _prearm_operation(registry, **op)
                staged = _stage_expected(registry, **op, expected="b"*64)
                fence = _StagedCommitFence(registry, **op, expected="b"*64)
                with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    with fence.hold(db):
                        with closing(sqlite3.connect(registry, timeout=0,
                                                     isolation_level=None)) as other:
                            with self.assertRaises(sqlite3.OperationalError):
                                other.execute("BEGIN IMMEDIATE")
                        db.execute("COMMIT")
                    consumed = staged[:13] + (1,)
                    self.assertEqual(self.read(registry), consumed)
                wrong = financial.with_name("authority.db")
                other_fence = _StagedCommitFence(registry, **op, expected="b"*64)
                with closing(sqlite3.connect(wrong, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(ValueError):
                        with other_fence.hold(db):
                            self.fail("wrong store admitted")
                    db.execute("ROLLBACK")
                self.assertEqual(self.read(registry), consumed)
                _publish_loss(registry, **identity, token="loss")

    def test_fresh_fence_cannot_replay_consumed_attempt_after_reopen(self):
        for journal in ("DELETE", "WAL"):
            for commit in (True, False):
                with (self.subTest(journal=journal, commit=commit),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, identity, op = self.fixture(directory, journal)
                    _prearm_operation(registry, **op)
                    staged = _stage_expected(registry, **op, expected="b"*64)
                    fence = _StagedCommitFence(registry, **op, expected="b"*64)
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                                         journal.lower())
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("INSERT INTO evidence VALUES ('first')")
                        with fence.hold(db):
                            db.execute("COMMIT" if commit else "ROLLBACK")
                    consumed = staged[:13] + (1,)
                    self.assertEqual(self.read(registry), consumed)
                    # New object and connection, no LOSS yet. Neither a
                    # successful commit nor a rolled-back attempt may replay.
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        snapshot = lambda: tuple(db.execute("SELECT value FROM evidence"))
                        fresh = _StagedCommitFence(registry, **op, expected="b"*64)
                        changes = db.total_changes
                        def forbidden_snapshot():
                            self.fail("consumed attempt reached financial snapshots")
                        with self.assertRaises(ValueError):
                            with _financial_write(db, {"evidence": forbidden_snapshot},
                                                  commit_fence=fresh):
                                self.fail("consumed attempt reached financial callback")
                        self.assertEqual(db.total_changes, changes)
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(snapshot(), (("first",),) if commit else ())
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    self.assertEqual(self.read(registry), consumed)
                    halted = _publish_loss(registry, **identity, token="loss")
                    self.assertEqual(halted[5], "loss")
                    self.assertEqual(halted[9:], consumed[9:])



    def test_bound_fence_checks_actual_prior_and_expected_commitments(self):
        for journal in ("DELETE", "WAL"):
            for scenario in ("valid", "stale_prior", "wrong_expected", "skip_precheck"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, _, op = self.fixture(directory, journal)
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        catalog = _catalog(db)
                        db.execute("BEGIN IMMEDIATE")
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("INSERT INTO evidence VALUES ('obligation')")
                        expected = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                        op = dict(op, prior=prior)
                        with closing(sqlite3.connect(registry)) as r:
                            r.execute("UPDATE veto_registry_v3 SET commitment=?", (prior,))
                            r.commit()
                        _prearm_operation(registry, **op)
                        staged = _stage_expected(registry, **op, expected=expected)
                        fence = _StagedCommitFence(registry, **op, expected=expected,
                                                   expected_catalog=catalog)
                        snapshot = lambda: tuple(db.execute("SELECT value FROM evidence"))
                        if scenario == "stale_prior":
                            db.execute("INSERT INTO evidence VALUES ('stale')")
                        if scenario == "skip_precheck":
                            db.execute("BEGIN IMMEDIATE")
                            db.execute("INSERT INTO evidence VALUES ('obligation')")
                            with self.assertRaises(ValueError):
                                with fence.hold(db):
                                    self.fail("bound fence without prior verification")
                            db.execute("ROLLBACK")
                        else:
                            def attempt():
                                with _financial_write(db, {"evidence": snapshot},
                                                      commit_fence=fence) as tx:
                                    if scenario == "stale_prior":
                                        self.fail("stale prior reached callback")
                                    tx.apply("evidence", db.execute,
                                             "INSERT INTO evidence VALUES (?)",
                                             ("wrong" if scenario == "wrong_expected"
                                              else "obligation",))
                            if scenario == "valid":
                                attempt()
                            else:
                                with self.assertRaises(ValueError):
                                    attempt()
                        self.assertFalse(db.in_transaction)
                    with closing(sqlite3.connect(financial)) as cold:
                        rows = cold.execute("SELECT value FROM evidence").fetchall()
                        self.assertEqual(rows, [("obligation",)] if scenario == "valid"
                                         else [("stale",)] if scenario == "stale_prior"
                                         else [])
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(),
                                         ("ok",))
                    self.assertEqual(self.read(registry),
                                     staged[:13] + (1,) if scenario == "valid" else staged)


    def test_scoped_owner_composes_bound_commit_fence(self):
        for journal in ("DELETE", "WAL"):
            for scenario in ("valid", "wrong_expected", "loss", "unscoped_write"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, identity, op = self.fixture(directory, journal)
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        catalog = _catalog(db)
                        db.execute("BEGIN IMMEDIATE")
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("INSERT INTO evidence VALUES ('obligation')")
                        expected = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                        op = dict(op, prior=prior)
                        with closing(sqlite3.connect(registry)) as r:
                            r.execute("UPDATE veto_registry_v3 SET commitment=?", (prior,))
                            r.commit()
                        _prearm_operation(registry, **op)
                        staged = _stage_expected(registry, **op, expected=expected)
                        fence = _StagedCommitFence(registry, **op, expected=expected,
                                                   expected_catalog=catalog)
                        snapshot = lambda: tuple(db.execute("SELECT value FROM evidence"))
                        if scenario == "loss":
                            _publish_loss(registry, **identity, token="loss")

                        def attempt():
                            with _scoped_financial_write(
                                    db, {"evidence": snapshot},
                                    {"evidence": {"evidence"}}, commit_fence=fence) as tx:
                                if scenario == "loss":
                                    self.fail("known LOSS reached callback")
                                if scenario == "unscoped_write":
                                    db.execute("INSERT INTO evidence VALUES ('forbidden')")
                                tx.apply("evidence", db.execute,
                                         "INSERT INTO evidence VALUES (?)",
                                         ("wrong" if scenario == "wrong_expected"
                                          else "obligation",))

                        if scenario == "valid":
                            attempt()
                        else:
                            with self.assertRaises((ValueError, FinancialTransactionError,
                                                    sqlite3.DatabaseError)):
                                attempt()
                        self.assertFalse(db.in_transaction)
                    with closing(sqlite3.connect(financial)) as cold:
                        self.assertEqual(cold.execute("SELECT value FROM evidence").fetchall(),
                                         [("obligation",)] if scenario == "valid" else [])
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchone(),
                                         ("ok",))
                    row = self.read(registry)
                    self.assertEqual(row[13], int(scenario == "valid"))
                    self.assertEqual(row[5], "loss" if scenario == "loss" else None)
                    self.assertEqual(row[9:13], staged[9:13])

    def test_receipt_fence_rejects_homogeneous_wrong_epoch_before_consumption(self):
        from alphora._financial_operation_receipt import (
            _RECEIPT_DDL, _append_receipt_locked,
        )
        for journal in ("DELETE", "WAL"):
            for history_epoch in ("epoch", "other-epoch"):
                with (self.subTest(journal=journal, history_epoch=history_epoch),
                      tempfile.TemporaryDirectory() as directory):
                    registry, financial, identity, op = self.fixture(directory, journal)
                    with closing(sqlite3.connect(financial, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_RECEIPT_DDL)
                        catalog = _catalog(db)
                        db.execute("BEGIN IMMEDIATE")
                        initial = _financial_state_commitment_locked(db, catalog)
                        _append_receipt_locked(db, catalog, **dict(identity, epoch=history_epoch),
                            revision=0, prior=initial, operation="first", request_digest="b"*64)
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("COMMIT")
                        op = dict(op, revision=1, prior=prior)
                        with closing(sqlite3.connect(registry)) as reg:
                            reg.execute("UPDATE veto_registry_v3 SET revision=1, commitment=?",
                                        (prior,))
                            reg.commit()
                        _prearm_operation(registry, **op)
                        staged = _stage_expected(registry, **op, expected="c"*64)
                        fence = _StagedCommitFence(registry, **op, expected="c"*64,
                            expected_catalog=catalog, trusted_request_digest="d"*64)
                        db.execute("BEGIN IMMEDIATE")
                        before = db.total_changes
                        if history_epoch == "epoch":
                            fence._require_unconsumed(db)
                        else:
                            with self.assertRaises(ValueError):
                                fence._require_unconsumed(db)
                        self.assertEqual(db.total_changes, before)
                        self.assertEqual(_financial_state_commitment_locked(db, catalog), prior)
                        db.execute("ROLLBACK")
                    self.assertEqual(self.read(registry), staged)

if __name__ == "__main__":
    unittest.main()
