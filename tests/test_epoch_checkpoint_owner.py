"""Composition tests: protected one-shot epoch around the actual local writer.

Synthetic fixtures only; no runtime, external adapter or restart authority.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._execution_epoch import _activate_epoch
from alphora._financial_preflight import _epoch_checkpoint_financial_write
from alphora._financial_transaction import FinancialTransactionError
from alphora._local_full_buy import _local_settlement_scope
from alphora.session_equity import SessionEquityCheckpoint

import test_checkpoint_admission_pin_regressions as fixture
from test_execution_epoch import provision, PIN


def owner(db, parts, epoch, pin):
    reads, tables = _local_settlement_scope(*parts)
    return _epoch_checkpoint_financial_write(
        db, reads, tables, epoch=epoch, session_id=fixture.SESSION,
        venue_config=fixture.CONFIG, settled_policy_revision="r1",
        checkpoint_pin=pin)


class EpochCheckpointOwnerTests(unittest.TestCase):
    def test_positive_late_loss_and_missing_pin(self):
        for journal in ("DELETE", "WAL"):
            for scenario in ("clear", "late_loss", "missing_pin"):
                with self.subTest(journal=journal, scenario=scenario), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = root / "financial.db"
                    fixture._create_financial_store(
                        path, session_id=fixture.SESSION,
                        venue_config=fixture.CONFIG,
                        checkpoint_opening_receipt=fixture.OPENING)
                    registry, _ = provision(root, journal)
                    epoch = _activate_epoch(registry, **PIN)
                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        old = fixture.pin(db)
                        before = tuple(db.iterdump())
                        parts = fixture.components(db)
                        if scenario == "clear":
                            with owner(db, parts, epoch, old) as tx:
                                created, book = fixture.admit(tx, parts)
                                self.assertEqual(created.status, "CREATED")
                                self.assertEqual(book.reserved_cash, D(5001))
                        elif scenario == "missing_pin":
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_CHECKPOINT_PIN_REQUIRED"):
                                with owner(db, parts, epoch, None):
                                    self.fail("missing checkpoint pin yielded")
                        else:
                            with self.assertRaisesRegex(
                                    FinancialTransactionError,
                                    "^FRESH_LOCAL_BUY_ADMISSION_MISMATCH$"):
                                with owner(db, parts, epoch, old) as tx:
                                    fixture.admit(tx, parts)
                                    state = tx.apply(
                                        "session_checkpoint",
                                        SessionEquityCheckpoint(db)._observe_in_transaction,
                                        session_id=fixture.SESSION,
                                        equity=D(98000), receipt=fixture.MARK,
                                        expected_revision=0, reconciled=True,
                                        marks_verified=True)
                                    self.assertTrue(state.halted)
                        self.assertFalse(db.in_transaction)
                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(fixture.pin(db), old)
                        for table in ("orders", "buy_intents"):
                            self.assertEqual(db.execute(
                                "SELECT COUNT(*) FROM main." + table).fetchone(),
                                (1 if scenario == "clear" else 0,))
                        if scenario != "clear":
                            self.assertEqual(tuple(db.iterdump()), before)
                            with self.assertRaises(ValueError):
                                with owner(db, fixture.components(db), epoch, old):
                                    self.fail("poisoned owner yielded")
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                         [("ok",)])
                    # This is one-shot containment, not restart recovery.
                    with self.assertRaises(ValueError):
                        _activate_epoch(registry, **PIN)

    def test_failure_after_financial_commit_retains_obligations(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "financial.db"
                fixture._create_financial_store(
                    path, session_id=fixture.SESSION,
                    venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                registry, _ = provision(root, journal)
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    old = fixture.pin(db)
                    parts = fixture.components(db)
                    provisional = False
                    original = epoch._check

                    def injected_check():
                        original()
                        if provisional and not db.in_transaction:
                            raise RuntimeError("injected post-COMMIT epoch check")

                    with patch.object(epoch, "_check", side_effect=injected_check):
                        with self.assertRaisesRegex(
                                RuntimeError, "injected post-COMMIT epoch check"):
                            with owner(db, parts, epoch, old) as tx:
                                fixture.admit(tx, parts)
                                provisional = True
                    self.assertFalse(db.in_transaction)
                with closing(fixture.connect(path, journal)) as db:
                    for table in ("orders", "buy_intents"):
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM main." + table).fetchone(), (1,))
                    before = tuple(db.iterdump())
                    with self.assertRaises(ValueError):
                        with owner(db, fixture.components(db), epoch, old):
                            self.fail("uncertain owner yielded")
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)

    def test_same_store_noop_then_admission_remains_usable(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "financial.db"
                fixture._create_financial_store(
                    path, session_id=fixture.SESSION,
                    venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                registry, _ = provision(root, journal)
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(path, journal)) as db:
                    pin = fixture.pin(db)
                    before = tuple(db.iterdump())
                    with owner(db, fixture.components(db), epoch, pin):
                        pass
                    self.assertEqual(tuple(db.iterdump()), before)
                with closing(fixture.connect(path, journal)) as db:
                    parts = fixture.components(db)
                    with owner(db, parts, epoch, pin) as tx:
                        created, book = fixture.admit(tx, parts)
                        self.assertEqual(created.status, "CREATED")
                        self.assertEqual(book.reserved_cash, D(5001))
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM main.orders").fetchone(), (1,))

    def test_identical_cold_replacement_after_noop_is_denied(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "financial.db"
                replacement = root / "replacement.db"
                fixture._create_financial_store(
                    path, session_id=fixture.SESSION,
                    venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                registry, _ = provision(root, journal)
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(path, journal)) as db:
                    pin = fixture.pin(db)
                    before = tuple(db.iterdump())
                    with owner(db, fixture.components(db), epoch, pin):
                        pass
                with closing(sqlite3.connect(path)) as src, \
                        closing(sqlite3.connect(replacement)) as dst:
                    src.backup(dst)
                path.rename(root / "retained.db")
                replacement.rename(path)
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(fixture.pin(db), pin)
                    with self.assertRaisesRegex(
                            ValueError, "^FINANCIAL_EPOCH_STORE_IDENTITY_MISMATCH$"):
                        with owner(db, fixture.components(db), epoch, pin):
                            self.fail("replacement yielded")
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertFalse(db.in_transaction)
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)
