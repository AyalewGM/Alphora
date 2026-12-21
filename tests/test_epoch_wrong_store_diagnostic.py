"""Failing-before contract: a protected epoch cannot cross financial stores.

Synthetic local fixtures only. First successful use establishes the minimum
continuity expectation for this diagnostic, not a trusted enrollment protocol.
Identical checkpoints and non-aliasing are insufficient to authenticate a store.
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


class EpochWrongStoreDiagnostic(unittest.TestCase):
    def test_epoch_cannot_admit_into_second_distinct_store(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                intended, substitute = root / "intended.db", root / "substitute.db"
                for path in (intended, substitute):
                    fixture._create_financial_store(
                        path, session_id=fixture.SESSION,
                        venue_config=fixture.CONFIG,
                        checkpoint_opening_receipt=fixture.OPENING)
                self.assertFalse(intended.samefile(substitute))
                registry, authority = provision(root, journal)
                self.assertFalse(substitute.samefile(registry))
                self.assertFalse(substitute.samefile(authority))
                epoch = _activate_epoch(registry, **PIN)
                with closing(fixture.connect(intended, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    trusted_pin = fixture.pin(db)
                    parts = fixture.components(db)
                    with owner(db, parts, epoch, trusted_pin) as tx:
                        created, book = fixture.admit(tx, parts)
                        self.assertEqual(created.status, "CREATED")
                        self.assertEqual(book.reserved_cash, D(5001))
                    original = tuple(db.iterdump())
                with closing(fixture.connect(substitute, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    self.assertEqual(fixture.pin(db), trusted_pin)
                    before = tuple(db.iterdump())
                    parts = fixture.components(db)
                    denied = False
                    try:
                        with owner(db, parts, epoch, trusted_pin) as tx:
                            fixture.admit(tx, parts)
                    except ValueError:
                        denied = True
                    self.assertFalse(db.in_transaction)
                # Separate subtests retain evidence even when denial is absent.
                with self.subTest(assertion="deny wrong store"):
                    self.assertTrue(denied, "epoch admitted a distinct financial store")
                with closing(fixture.connect(substitute, journal)) as db:
                    with self.subTest(assertion="cold substitute unchanged"):
                        self.assertEqual(tuple(db.iterdump()), before)
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM main.orders").fetchone(), (0,))
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM main.buy_intents").fetchone(), (0,))
                        self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                         D(0))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with closing(fixture.connect(intended, journal)) as db:
                    self.assertEqual(tuple(db.iterdump()), original)
                    self.assertEqual(fixture.components(db)[0]._snapshot().reserved_cash,
                                     D(5001))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                with self.subTest(assertion="no cold reactivation"):
                    with self.assertRaises(ValueError):
                        _activate_epoch(registry, **PIN)
