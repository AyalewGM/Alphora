"""Failing-before contract for in-place rollback with unchanged file identity.

Synthetic SQLite backup/restore after closing all financial connections.
A retained forensic copy is evidence, not permission to recover or resume.
No runtime, real orders, dispatch, enrollment, or live replacement race.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._execution_epoch import _activate_epoch
from alphora._financial_transaction import FinancialTransactionError
import test_checkpoint_admission_pin_regressions as fixture
from test_epoch_checkpoint_owner import owner
from test_execution_epoch import PIN, provision


def _file_identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def _backup(source, target):
    with closing(sqlite3.connect(source)) as src, \
            closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


class InPlaceFinancialRollbackDiagnostic(unittest.TestCase):
    def test_same_inode_stale_backup_must_not_admit(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "financial.db"
                stale = root / "stale.db"
                retained = root / "retained.db"
                fixture._create_financial_store(
                    path, session_id=fixture.SESSION,
                    venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                registry, authority = provision(root, journal)
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    pin = fixture.pin(db)
                    pristine = tuple(db.iterdump())
                _backup(path, stale)
                identity = _file_identity(path)
                with closing(fixture.connect(path, journal)) as db:
                    parts = fixture.components(db)
                    with owner(db, parts, epoch, pin) as tx:
                        created, book = fixture.admit(tx, parts)
                        self.assertEqual(created.status, "CREATED")
                        self.assertEqual(book.reserved_cash, D(5001))
                    committed = tuple(db.iterdump())
                    self.assertNotEqual(committed, pristine)
                _backup(path, retained)
                self.assertEqual(_file_identity(path), identity)
                for target in (path, stale, retained):
                    for suffix in ("-wal", "-shm", "-journal"):
                        self.assertFalse(Path(str(target) + suffix).exists())
                # Restore older contents into the very same inode using
                # SQLite backup, rather than replacing the pathname.
                _backup(stale, path)
                self.assertEqual(_file_identity(path), identity)
                for protected in (registry, authority):
                    self.assertFalse(path.samefile(protected))
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    self.assertEqual(fixture.pin(db), pin)
                    self.assertEqual(tuple(db.iterdump()), pristine)
                    parts = fixture.components(db)
                    denied = False
                    try:
                        with owner(db, parts, epoch, pin) as tx:
                            fixture.admit(tx, parts)
                    except (ValueError, FinancialTransactionError):
                        denied = True
                    self.assertFalse(db.in_transaction)
                with self.subTest(assertion="deny in-place rollback"):
                    self.assertTrue(denied)
                with closing(fixture.connect(path, journal)) as db:
                    with self.subTest(assertion="unchanged stale store"):
                        self.assertEqual(tuple(db.iterdump()), pristine)
                    for table in ("orders", "buy_intents"):
                        with self.subTest(assertion=table):
                            self.assertEqual(db.execute(
                                "SELECT COUNT(*) FROM main." + table).fetchone(), (0,))
                    with self.subTest(assertion="no new hold"):
                        self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                         D(0))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with closing(fixture.connect(retained, journal)) as db:
                    self.assertEqual(tuple(db.iterdump()), committed)
                    self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                     D(5001))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)
