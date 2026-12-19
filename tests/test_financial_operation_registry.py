"""Restricted V3 registry regressions, not runtime acceptance."""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest

from alphora._financial_operation_registry import (
    _OPERATION_DDL, _prearm_operation, _stage_expected, _publish_loss,
)


class FinancialOperationRegistryTests(unittest.TestCase):
    def fixture(self, directory, journal):
        registry, authority, financial = (Path(directory) / name for name in
                                         ("registry.db", "authority.db", "financial.db"))
        for path in (authority, financial):
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE evidence (value TEXT)")
                db.commit()
        stat = financial.stat()
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone()[0],
                             journal.lower())
            db.execute(_OPERATION_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch", None,
                        str(financial), stat.st_dev, stat.st_ino, 0, "a"*64, None, None))
            db.commit()
        identity = dict(portfolio="portfolio", authority="authority", epoch="epoch")
        op = dict(**identity, store=financial, revision=0, prior="a"*64, operation="op")
        return registry, financial, identity, op

    def read(self, registry):
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            return db.execute("SELECT * FROM veto_registry_v3").fetchone()

    def test_pending_staging_and_loss_are_one_way(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                registry, _, identity, op = self.fixture(directory, journal)
                pending = _prearm_operation(registry, **op)
                self.assertEqual(self.read(registry), pending)
                self.assertEqual(pending[9:], (0, "a"*64, "op", None))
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


if __name__ == "__main__":
    unittest.main()
