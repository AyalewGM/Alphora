"""Registry-first prerequisite, assuming separately protected registry."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._independent_veto_prepare import _REGISTERED_DDL, _registered_clear_scope
from alphora._registered_veto_registry import (
    _REGISTRY_DDL, _registry_clear_scope, _registry_prepare,
)

PORTFOLIO = "paper-registry-test"
AUTHORITY = "authority-registry-test"
PIN = dict(portfolio=PORTFOLIO, authority=AUTHORITY)


def provision(root, journal):
    registry = root / "registry.sqlite"
    authority = root / "authority.sqlite"
    clone = root / "clone.sqlite"
    with closing(sqlite3.connect(authority)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_REGISTERED_DDL)
        db.execute("INSERT INTO veto_prepare_v2 VALUES (1,?,?,0,'CLEAR',NULL)",
                   (PORTFOLIO, AUTHORITY))
        db.commit()
        with closing(sqlite3.connect(clone)) as target:
            db.backup(target)
    with closing(sqlite3.connect(registry)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_REGISTRY_DDL)
        db.execute("INSERT INTO veto_registry_v1 VALUES (1,?,?,?,0,NULL)",
                   (PORTFOLIO, AUTHORITY, str(authority.resolve())))
        db.commit()
    return registry, authority, clone


class RegistryFirstVetoTests(unittest.TestCase):
    def assert_blocked(self, registry):
        with self.assertRaises(ValueError):
            with _registry_clear_scope(registry, **PIN):
                self.fail("committed registry veto ignored")

    def test_registry_veto_survives_local_failure_and_stale_restore(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                registry, authority, clone = provision(Path(tmp), journal)
                with _registry_clear_scope(registry, **PIN):
                    pass
                with patch("alphora._registered_veto_registry._prepare_registered_veto",
                           side_effect=RuntimeError("interrupted preparation")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted preparation"):
                        _registry_prepare(registry, **PIN, token="first")
                for local in (authority, clone):
                    with _registered_clear_scope(local, **PIN, minimum_generation=0):
                        pass
                self.assert_blocked(registry)
                with self.assertRaises(ValueError):
                    _registry_prepare(registry, **PIN, token="other")
                for _ in range(2):
                    self.assertEqual(_registry_prepare(registry, **PIN, token="first"),
                                     (1, "PENDING", "first"))
                with closing(sqlite3.connect(clone)) as source:
                    with closing(sqlite3.connect(authority)) as target:
                        source.backup(target)
                with _registered_clear_scope(authority, **PIN, minimum_generation=0):
                    pass
                self.assert_blocked(registry)

    def test_missing_authority_still_arms_registry(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                registry, authority, clone = provision(Path(tmp), journal)
                authority.unlink()
                with self.assertRaises(FileNotFoundError):
                    _registry_prepare(registry, **PIN, token="first")
                clone.rename(authority)
                self.assert_blocked(registry)
                self.assertEqual(_registry_prepare(registry, **PIN, token="first"),
                                 (1, "PENDING", "first"))

    def test_missing_mismatched_or_busy_registry_blocks(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                registry, _, _ = provision(root, journal)
                missing = root / "missing.sqlite"
                with self.assertRaises(FileNotFoundError):
                    with _registry_clear_scope(missing, **PIN):
                        self.fail("missing registry")
                self.assertFalse(missing.exists())
                with self.assertRaises(ValueError):
                    with _registry_clear_scope(registry, portfolio=PORTFOLIO, authority="wrong"):
                        self.fail("mismatched registry")
                with _registry_clear_scope(registry, **PIN):
                    with self.assertRaises(sqlite3.OperationalError):
                        _registry_prepare(registry, **PIN, token="blocked")
                with self.assertRaises(RuntimeError):
                    with _registry_clear_scope(registry, **PIN):
                        raise RuntimeError("caller failed")
                self.assertEqual(_registry_prepare(registry, **PIN, token="first"),
                                 (1, "PENDING", "first"))
