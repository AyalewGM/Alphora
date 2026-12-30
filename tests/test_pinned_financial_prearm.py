"""Pinned prearm composition, synthetic prerequisite only; no order path."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _prearm_pinned_operation,
)
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked


class PinnedFinancialPrearmTests(unittest.TestCase):
    def test_current_commitment_and_exact_registry_row_required(self):
        for journal in ("DELETE", "WAL"):
            for scenario in ("current", "stale_store", "stale_registry", "loss",
                             "interrupted_before_open", "process_death_before_open", "missing_authority"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as tmp):
                    root = Path(tmp).resolve()
                    registry, authority, store = (root / n for n in
                                                   ("registry.db", "authority.db", "financial.db"))
                    # Construct separately pinned synthetic evidence.
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        db.execute("CREATE TABLE evidence(value TEXT)")
                        db.execute("INSERT INTO evidence VALUES ('prior')")
                        db.execute("BEGIN IMMEDIATE")
                        catalog = _catalog(db)
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                        if scenario == "stale_store":
                            db.execute("UPDATE evidence SET value='restored'")
                    info = store.stat()
                    expected = (1, "portfolio", "authority", str(authority), "epoch",
                                None, str(store), info.st_dev, info.st_ino, 0,
                                prior, None, None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   expected)
                        if scenario == "stale_registry":
                            db.execute("UPDATE veto_registry_v3 SET revision=1")
                        if scenario == "loss":
                            db.execute("UPDATE veto_registry_v3 SET veto='loss'")
                        db.commit()
                        before = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                    args = dict(expected_row=expected, expected_catalog=catalog, operation="op")
                    if scenario == "missing_authority":
                        authority.unlink()
                    if scenario == "current":
                        observed = _prearm_pinned_operation(registry, **args)
                        self.assertEqual(observed, expected[:11] + ("op", None, 0))
                        with self.assertRaises(ValueError):
                            _prearm_pinned_operation(registry, **args)
                    elif scenario == "interrupted_before_open":
                        # A separate cold connection must see the durable
                        # PENDING row before any financial connection opens.
                        observed = expected[:11] + ("op", None, 0)

                        def interrupted(*args, **kwargs):
                            with closing(sqlite3.connect(registry)) as reopened:
                                self.assertEqual(reopened.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(),
                                    observed)
                            raise KeyboardInterrupt

                        with patch("alphora._financial_connection_policy."
                                   "_open_enrolled_financial_connection",
                                   side_effect=interrupted):
                            with self.assertRaises(KeyboardInterrupt):
                                _prearm_pinned_operation(registry, **args)
                        with self.assertRaises(ValueError):
                            _prearm_pinned_operation(registry, **args)
                    elif scenario == "process_death_before_open":
                        # A real child process exits without running cleanup
                        # immediately after publication and before financial open.
                        # The parent supplies the synthetic pins; the child
                        # never reconstructs them from the candidate store.
                        child = """
import ast, os, sqlite3, sys
from contextlib import closing
from unittest.mock import patch
from alphora._financial_operation_registry import _prearm_pinned_operation
registry, row, catalog, journal = sys.argv[1:]
row, catalog = ast.literal_eval(row), ast.literal_eval(catalog)
def interrupted(*args, **kwargs):
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == (journal,)
        assert db.execute("SELECT * FROM veto_registry_v3").fetchone() == (
            row[:11] + ("op", None, 0))
    os._exit(73)
with patch("alphora._financial_connection_policy._open_enrolled_financial_connection",
           side_effect=interrupted):
    _prearm_pinned_operation(registry, expected_row=row,
                             expected_catalog=catalog, operation="op")
raise AssertionError("prearm did not reach crash boundary")
"""
                        result = subprocess.run(
                            [sys.executable, "-c", child, str(registry),
                             repr(expected), repr(catalog), journal.lower()],
                            capture_output=True, text=True, timeout=30, check=False)
                        self.assertEqual(result.returncode, 73,
                                         result.stdout + result.stderr)
                        observed = expected[:11] + ("op", None, 0)
                        with self.assertRaises(ValueError):
                            _prearm_pinned_operation(registry, **args)
                    else:
                        with self.assertRaises(ValueError):
                            _prearm_pinned_operation(registry, **args)
                        # Valid independent pin + invalid financial state
                        # preserves quarantine. A stale registry pin cannot
                        # alter another generation or existing LOSS.
                        observed = (expected[:11] + ("op", None, 0)
                                    if scenario == "stale_store" else before)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         observed)
                    with closing(sqlite3.connect(store)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        self.assertEqual(db.execute("SELECT value FROM evidence").fetchall(),
                                         [("restored" if scenario == "stale_store" else "prior",)])

    def test_observation_readback_requires_both_authorities_and_preserves_unknown(self):
        from time import monotonic_ns
        from alphora._financial_operation_registry import _observe_after_pinned_prearm
        from alphora._independent_veto_prepare import _prepare_registered_veto

        for journal in ("DELETE", "WAL"):
            for scenario in ("clear", "authority-only-loss", "financial-full"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as tmp):
                    root = Path(tmp).resolve()
                    registry, authority, store = (root / name for name in
                                                  ("registry.db", "authority.db", "financial.db"))
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES "
                                   "(1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute("CREATE TABLE evidence(value TEXT)")
                        db.execute("INSERT INTO evidence VALUES ('prior')")
                        db.execute("BEGIN IMMEDIATE")
                        catalog = _catalog(db)
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                    info = store.stat()
                    expected = (1, "portfolio", "authority", str(authority), "epoch",
                                None, str(store), info.st_dev, info.st_ino, 0,
                                prior, None, None, 0)
                    pending = expected[:11] + ("observe", None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   expected)
                        db.commit()

                    def observe():
                        # PENDING is durable before observation or failure.
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        if scenario == "authority-only-loss":
                            # Simulate the durable first half of a competing
                            # LOSS publication; its registry half has not run.
                            _prepare_registered_veto(
                                authority, portfolio="portfolio", authority="authority",
                                minimum_generation=0, token="competing-loss")
                        elif scenario == "financial-full":
                            # Real per-database SQLite page exhaustion, not
                            # an asserted negative mark or disk-wide failure.
                            with closing(sqlite3.connect(store, isolation_level=None)) as db:
                                pages = db.execute("PRAGMA page_count").fetchone()[0]
                                self.assertEqual(db.execute(
                                    f"PRAGMA max_page_count={pages}").fetchone(), (pages,))
                                db.execute("INSERT INTO evidence VALUES (zeroblob(1048576))")
                            self.fail("expected SQLITE_FULL")
                        return True

                    args = dict(expected_row=expected, expected_catalog=catalog,
                                operation="observe", loss_token="own-loss",
                                observe=observe, deadline_ns=monotonic_ns() + 30_000_000_000)
                    if scenario == "clear":
                        self.assertEqual(_observe_after_pinned_prearm(registry, **args), pending)
                    elif scenario == "authority-only-loss":
                        with self.assertRaises(ValueError):
                            _observe_after_pinned_prearm(registry, **args)
                    else:
                        with self.assertRaises(sqlite3.OperationalError) as caught:
                            _observe_after_pinned_prearm(registry, **args)
                        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
                    # No fresh operation or automatic retry; unknown capacity
                    # failure must not be converted into a fabricated LOSS.
                    with self.assertRaises(ValueError):
                        _prearm_pinned_operation(registry, expected_row=expected,
                                                 expected_catalog=catalog, operation="retry")
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         pending)
                    with closing(sqlite3.connect(authority)) as db:
                        state = db.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone()
                        self.assertEqual(state, (1, "PENDING", "competing-loss")
                                         if scenario == "authority-only-loss" else
                                         (0, "CLEAR", None))
                    with closing(sqlite3.connect(store)) as db:
                        self.assertEqual(db.execute("SELECT value FROM evidence").fetchall(),
                                         [("prior",)])
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
