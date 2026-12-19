"""One-shot protected-registry epoch prerequisites (not OMS acceptance)."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from alphora._execution_epoch import _EPOCH_DDL, _activate_epoch
from alphora._independent_veto_prepare import _REGISTERED_DDL, _registered_clear_scope

PIN = dict(portfolio="epoch-paper", authority="epoch-authority")


def provision(root, journal):
    registry, authority = root / "registry.sqlite", root / "authority.sqlite"
    with closing(sqlite3.connect(authority)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_REGISTERED_DDL)
        db.execute("INSERT INTO veto_prepare_v2 VALUES(1,?,?,0,'CLEAR',NULL)",
                   (PIN["portfolio"], PIN["authority"]))
        db.commit()
    with closing(sqlite3.connect(registry)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_EPOCH_DDL)
        db.execute("INSERT INTO veto_registry_v2 VALUES(1,?,?,?,NULL,NULL)",
                   (PIN["portfolio"], PIN["authority"], str(authority.resolve())))
        db.commit()
    return registry, authority


class ExecutionEpochTests(unittest.TestCase):
    def test_one_shot_activation_and_veto(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                registry, _ = provision(Path(tmp), mode)
                owner = _activate_epoch(registry, **PIN)
                with owner.clear_scope():
                    pass
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)
                with patch("alphora._execution_epoch.os.getpid",
                           return_value=owner._pid + 1):
                    with self.assertRaises(ValueError):
                        with owner.clear_scope():
                            self.fail("foreign process")
                self.assertEqual(owner.prepare_veto("first"), (1, "PENDING", "first"))
                self.assertEqual(owner.prepare_veto("first"), (1, "PENDING", "first"))
                with self.assertRaises(ValueError):
                    owner.prepare_veto("different")
                with self.assertRaises(ValueError):
                    with owner.clear_scope():
                        self.fail("veto cleared")

    def test_cold_busy_prearm_refuses_fresh_activation(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                registry, authority = provision(Path(tmp), mode)
                result = subprocess.run(
                    [sys.executable, "-c", """
import os, sqlite3, sys
from alphora._execution_epoch import _activate_epoch
owner = _activate_epoch(sys.argv[1], portfolio=sys.argv[2], authority=sys.argv[3])
with owner.clear_scope():
    pass
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("BEGIN IMMEDIATE")
try:
    owner.prepare_veto("interrupted")
except sqlite3.OperationalError as exc:
    if exc.sqlite_errorcode & 255 != sqlite3.SQLITE_BUSY:
        raise
else:
    os._exit(99)
db.close()
try:
    with owner.clear_scope():
        os._exit(98)
except ValueError:
    os._exit(73)
""", str(registry), PIN["portfolio"], PIN["authority"]],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 73, result.stderr)
                with closing(sqlite3.connect(registry)) as db:
                    epoch, veto = db.execute(
                        "SELECT epoch,veto FROM veto_registry_v2").fetchone()
                    self.assertIsNotNone(epoch)
                    self.assertIsNone(veto)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                with _registered_clear_scope(authority, **PIN, minimum_generation=0):
                    pass
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)

    def test_overlap_and_unknown_local_prepare_remain_poisoned(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                registry, authority = provision(Path(tmp), mode)
                owner = _activate_epoch(registry, **PIN)
                with self.assertRaises(ValueError):
                    with owner.clear_scope():
                        with self.assertRaises(ValueError):
                            owner.prepare_veto("first")
                with self.assertRaises(ValueError):
                    with owner.clear_scope():
                        self.fail("overlap cleared")
                with patch("alphora._execution_epoch._prepare_registered_veto",
                           side_effect=RuntimeError("local failure")):
                    with self.assertRaisesRegex(RuntimeError, "local failure"):
                        owner.prepare_veto("first")
                with _registered_clear_scope(authority, **PIN, minimum_generation=0):
                    pass
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)
                self.assertEqual(owner.prepare_veto("first"), (1, "PENDING", "first"))
                with self.assertRaises(ValueError):
                    with owner.clear_scope():
                        self.fail("retry cleared")

    def test_busy_activation_and_missing_registry_refuse(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                registry, _ = provision(root, mode)
                with closing(sqlite3.connect(registry, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(sqlite3.OperationalError):
                        _activate_epoch(registry, **PIN)
                    self.assertEqual(db.execute(
                        "SELECT epoch,veto FROM veto_registry_v2").fetchone(), (None, None))
                with self.assertRaises(FileNotFoundError):
                    _activate_epoch(root / "missing.sqlite", **PIN)
                self.assertFalse((root / "missing.sqlite").exists())
                owner = _activate_epoch(registry, **PIN)
                with owner.clear_scope():
                    pass
