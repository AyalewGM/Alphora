"""Characterize epoch overlap containment and static path aliases.

These private-component tests do not establish identity-bound runtime authority,
durable LOSS publication, dispatch safety or restart recovery.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import os
import queue
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from alphora._execution_epoch import _activate_epoch
from alphora._financial_preflight import _epoch_checkpoint_financial_write
from alphora._scoped_financial_transaction import _ScopedFinancialWrite

import test_checkpoint_admission_pin_regressions as fixture
from test_epoch_checkpoint_owner import owner
from test_execution_epoch import PIN, provision


class EpochOverlapAliasRegressions(unittest.TestCase):
    def _overlap(self, epoch):
        outcomes = queue.Queue()

        def contender():
            try:
                epoch.prepare_veto("overlap")
            except BaseException as exc:
                outcomes.put(exc)
            else:
                outcomes.put(None)

        worker = threading.Thread(target=contender, daemon=True)
        worker.start()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "overlap did not fail promptly")
        self.assertIsInstance(outcomes.get_nowait(), ValueError)
        self.assertTrue(epoch._poisoned.is_set())

    def test_overlap_before_and_after_final_checks(self):
        for journal in ("DELETE", "WAL"):
            for late in (False, True):
                with self.subTest(journal=journal, late=late), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = root / "financial.db"
                    fixture._create_financial_store(
                        path, session_id=fixture.SESSION,
                        venue_config=fixture.CONFIG,
                        checkpoint_opening_receipt=fixture.OPENING)
                    registry, _ = provision(root, journal)
                    epoch = _activate_epoch(registry, **PIN)
                    phases = []
                    original = _ScopedFinancialWrite._verify_final_checks
                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        old = fixture.pin(db)
                        parts = fixture.components(db)
                        before = tuple(db.iterdump())

                        def instrumented_final_checks(scoped):
                            original(scoped)
                            phases.append("final_checks")
                            if late:
                                self.assertTrue(db.in_transaction)
                                self._overlap(epoch)
                                phases.append("late_poison")

                        # No production checks are replaced or suppressed. The
                        # contender runs after the real final checks return,
                        # before the common owner attempts its financial COMMIT.
                        with patch.object(_ScopedFinancialWrite,
                                          "_verify_final_checks",
                                          instrumented_final_checks):
                            with self.assertRaises(ValueError):
                                with owner(db, parts, epoch, old) as tx:
                                    created, book = fixture.admit(tx, parts)
                                    self.assertEqual(created.status, "CREATED")
                                    self.assertEqual(book.reserved_cash, D(5001))
                                    phases.append("provisional")
                                    if not late:
                                        self._overlap(epoch)
                                        phases.append("early_poison")
                                phases.append("returned")
                        self.assertEqual(phases, (
                            ["provisional", "final_checks", "late_poison"]
                            if late else ["provisional", "early_poison"]))
                        self.assertFalse(db.in_transaction)

                    # A raised outer check is not evidence of rollback. In the
                    # late window the current private component commits, so
                    # the obligation MUST be retained and not blindly retried.
                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        self.assertEqual(fixture.pin(db), old)
                        self.assertEqual(db.execute(
                            "SELECT status FROM main.orders").fetchall(),
                            [("CREATED",)] if late else [])
                        self.assertEqual(db.execute(
                            "SELECT status FROM main.buy_intents").fetchall(),
                            [("OPEN",)] if late else [])
                        book = fixture.components(db)[0]._snapshot()
                        self.assertEqual(book.reserved_cash, D(5001 if late else 0))
                        if not late:
                            self.assertEqual(tuple(db.iterdump()), before)
                        committed = tuple(db.iterdump())
                        with self.assertRaises(ValueError):
                            with owner(db, fixture.components(db), epoch, old):
                                self.fail("poisoned owner yielded")
                        self.assertEqual(tuple(db.iterdump()), committed)
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                         [("ok",)])
                    # A new owner cannot activate from the protected durable
                    # registry, even if the contender could not publish a veto.
                    with self.assertRaises(ValueError):
                        _activate_epoch(registry, **PIN)

    def test_registry_and_authority_static_aliases_rejected(self):
        for journal in ("DELETE", "WAL"):
            for target in ("registry", "authority"):
                for link in ("hard", "symbolic"):
                    with self.subTest(journal=journal, target=target, link=link), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        registry, authority = provision(root, journal)
                        epoch = _activate_epoch(registry, **PIN)
                        path = root / "financial-alias.db"
                        original = registry if target == "registry" else authority
                        if link == "hard":
                            os.link(original, path)
                        else:
                            path.symlink_to(original)
                        self.assertTrue(path.samefile(original))
                        # Read-only alias, no journal-mode change or SQL writes.
                        # The non-None sentinel reaches the alias gate before
                        # any financial snapshots/pin can be consumed.
                        with closing(sqlite3.connect(
                                path.as_uri() + "?mode=ro", uri=True,
                                isolation_level=None)) as db:
                            with self.assertRaisesRegex(
                                    ValueError, "^FINANCIAL_EPOCH_STORE_ALIAS$"):
                                with _epoch_checkpoint_financial_write(
                                        db, {}, {}, epoch=epoch,
                                        session_id=fixture.SESSION,
                                        venue_config=fixture.CONFIG,
                                        settled_policy_revision="r1",
                                        checkpoint_pin=object()):
                                    self.fail("aliased store yielded")
                            self.assertFalse(db.in_transaction)
                        path.unlink()
                        self.assertTrue(epoch._poisoned.is_set())
                        for protected in (registry, authority):
                            with closing(sqlite3.connect(protected)) as db:
                                self.assertEqual(db.execute(
                                    "PRAGMA journal_mode").fetchone(),
                                    (journal.lower(),))
                                self.assertEqual(db.execute(
                                    "PRAGMA integrity_check").fetchall(), [("ok",)])
                        with self.assertRaises(ValueError):
                            _activate_epoch(registry, **PIN)
