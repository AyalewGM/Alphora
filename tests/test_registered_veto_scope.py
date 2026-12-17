"""Registered veto lock contract, not production admission or registry."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora._independent_veto_prepare import (
    _DDL, _REGISTERED_DDL, _prepare_registered_veto, _registered_clear_scope,
)

PORTFOLIO = "paper-test"
AUTHORITY = "registered-test-unique-01"
TOKEN = "prepare-one"
PIN = dict(portfolio=PORTFOLIO, authority=AUTHORITY, minimum_generation=0)

CHILD = """
import sys, sqlite3
from alphora._independent_veto_prepare import _prepare_registered_veto
try:
    _prepare_registered_veto(sys.argv[1], portfolio="paper-test",
        authority="registered-test-unique-01", minimum_generation=0, token="prepare-one")
except sqlite3.OperationalError as exc:
    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
        raise
    sys.exit(73)
"""


def provision(path, journal, authority=AUTHORITY, legacy=False):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_DDL if legacy else _REGISTERED_DDL)
        if legacy:
            db.execute("INSERT INTO veto_prepare_v1 VALUES (1,?,0,'CLEAR',NULL)",
                       (PORTFOLIO,))
        else:
            db.execute("INSERT INTO veto_prepare_v2 VALUES (1,?,?,0,'CLEAR',NULL)",
                       (PORTFOLIO, authority))
        db.commit()


class RegisteredVetoTests(unittest.TestCase):
    def test_scope_serializes_preparation_and_pending_blocks_reopen(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "authority.sqlite"
                provision(path, journal)
                with _registered_clear_scope(path, **PIN):
                    child = subprocess.run([sys.executable, "-c", CHILD, str(path)],
                                           capture_output=True, text=True, timeout=30)
                    self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                child = subprocess.run([sys.executable, "-c", CHILD, str(path)],
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertEqual(_prepare_registered_veto(path, **PIN, token=TOKEN),
                                 (1, "PENDING", TOKEN))
                with self.assertRaises(ValueError):
                    _prepare_registered_veto(path, **PIN, token="different-token")
                with self.assertRaises(ValueError):
                    with _registered_clear_scope(path, **PIN):
                        self.fail("PENDING must not enter scope")

    def test_wrong_missing_legacy_or_stale_store_blocks_scope(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "authority.sqlite"
                with self.assertRaises(sqlite3.Error):
                    with _registered_clear_scope(path, **PIN):
                        self.fail("missing store")
                self.assertFalse(path.exists())
                provision(path, journal, legacy=True)
                with self.assertRaises(ValueError):
                    with _registered_clear_scope(path, **PIN):
                        self.fail("legacy identity")
                other = Path(tmp) / "other.sqlite"
                provision(other, journal, authority="different-authority")
                with self.assertRaises(ValueError):
                    with _registered_clear_scope(other, **PIN):
                        self.fail("different identity")
                with self.assertRaises(ValueError):
                    _prepare_registered_veto(other, **PIN, token=TOKEN)
                fresh = Path(tmp) / "fresh.sqlite"
                provision(fresh, journal)
                with self.assertRaises(ValueError):
                    with _registered_clear_scope(fresh, **dict(PIN, minimum_generation=1)):
                        self.fail("stale generation")
                with self.assertRaises(ValueError):
                    _prepare_registered_veto(fresh, **dict(PIN, minimum_generation=1),
                                             token=TOKEN)
                for invalid in (True, -1, 2, None):
                    with self.assertRaises(ValueError):
                        with _registered_clear_scope(fresh, **dict(PIN, minimum_generation=invalid)):
                            self.fail("invalid registry generation")
                # A caller failure must release the scope's lock.
                with self.assertRaisesRegex(RuntimeError, "local failure"):
                    with _registered_clear_scope(fresh, **PIN):
                        raise RuntimeError("local failure")
                self.assertEqual(_prepare_registered_veto(fresh, **PIN, token=TOKEN),
                                 (1, "PENDING", TOKEN))
