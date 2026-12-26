"""Failing-before contract for cold replacement at the original financial path.

Synthetic local component only; no runtime, dispatch, or trusted enrollment.
A path string and matching checkpoint pin do not authenticate store identity.
The original #307 distinct-path diagnostic remains unchanged.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest

from alphora._execution_epoch import _activate_epoch
import test_checkpoint_admission_pin_regressions as fixture
from test_epoch_checkpoint_owner import owner
from test_execution_epoch import PIN, provision


class SamePathFinancialReplacementDiagnostic(unittest.TestCase):
    def test_same_path_replacement_must_not_admit(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "financial.db"
                original = root / "retained.db"
                replacement = root / "replacement.db"
                for target in (path, replacement):
                    fixture._create_financial_store(
                        target, session_id=fixture.SESSION,
                        venue_config=fixture.CONFIG,
                        checkpoint_opening_receipt=fixture.OPENING)
                registry, authority = provision(root, journal)
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    pin = fixture.pin(db)
                    parts = fixture.components(db)
                    with owner(db, parts, epoch, pin) as tx:
                        created, book = fixture.admit(tx, parts)
                        self.assertEqual(created.status, "CREATED")
                        self.assertEqual(book.reserved_cash, D(5001))
                    original_dump = tuple(db.iterdump())
                # All connections are closed before rename. Never move a live WAL.
                for target in (path, replacement):
                    for suffix in ("-wal", "-shm", "-journal"):
                        self.assertFalse(Path(str(target) + suffix).exists())
                self.assertFalse(path.samefile(replacement))
                path.rename(original)
                replacement.rename(path)
                self.assertFalse(path.samefile(original))
                for control in (registry, authority):
                    self.assertFalse(path.samefile(control))
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    self.assertEqual(fixture.pin(db), pin)
                    before = tuple(db.iterdump())
                    parts = fixture.components(db)
                    denied = False
                    try:
                        with owner(db, parts, epoch, pin) as tx:
                            fixture.admit(tx, parts)
                    except ValueError:
                        denied = True
                    self.assertFalse(db.in_transaction)
                with self.subTest(assertion="deny replacement"):
                    self.assertTrue(denied)
                with closing(fixture.connect(path, journal)) as db:
                    with self.subTest(assertion="unchanged replacement"):
                        self.assertEqual(tuple(db.iterdump()), before)
                    # Independent assertions: a dump mismatch must not hide
                    # the exact persisted order, intent or reservation counts.
                    for table in ("orders", "buy_intents"):
                        with self.subTest(assertion=table):
                            self.assertEqual(db.execute(
                                "SELECT COUNT(*) FROM main." + table).fetchone(), (0,))
                    with self.subTest(assertion="reserved cash"):
                        self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                         D(0))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with closing(fixture.connect(original, journal)) as db:
                    self.assertEqual(tuple(db.iterdump()), original_dump)
                    self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                     D(5001))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with self.assertRaises(ValueError):
                    _activate_epoch(registry, **PIN)
