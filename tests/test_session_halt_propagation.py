"""Synthetic persisted halt propagation; not operational OMS acceptance."""
from dataclasses import replace
from decimal import Decimal as D
import hashlib
from pathlib import Path
import tempfile
import unittest

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import equity_epoch_snapshot
from alphora.session_halt_propagation import propagate_committed_checkpoint_halt


class SessionHaltPropagationTests(unittest.TestCase):
    identity = dict(authority_id="a" * 64, account_digest="b" * 64, generation=1)
    session = "2026-11-02"

    def test_committed_veto_propagates_without_releasing_reservations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=self.session)
            try:
                db = book._db
                checkpoint = SessionEquityCheckpoint(db)
                checkpoint.bootstrap(self.session, D(100000), "c" * 64,
                                     proven_new_book=True)
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                reserved = book.reserve_buy(
                    "pending", account, BuyProposal("SPY", D(100), D(40), D(39)),
                    reconciled=True)
                self.assertEqual(reserved.reserved_cash, D(4000))
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_NOT_HALTED"):
                    propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(book.snapshot(), reserved)
                args = dict(session_id=self.session, equity=D(98000),
                            receipt=hashlib.sha256(b"synthetic loss").hexdigest(),
                            expected_revision=checkpoint.snapshot().revision,
                            reconciled=True, marks_verified=True)
                db.execute("BEGIN IMMEDIATE")
                self.assertTrue(checkpoint.observe(**args).halted)
                with self.assertRaisesRegex(ValueError, "SEPARATE_TRANSACTION"):
                    propagate_committed_checkpoint_halt(book, **self.identity)
                db.rollback()
                self.assertFalse(checkpoint.snapshot().halted)
                checkpoint.observe(**args)
                expected = equity_epoch_snapshot(db, **self.identity)
                self.assertFalse(book.terminal_halted())
                # Unauthorized trigger write rolls back propagation, while
                # the earlier checkpoint veto remains durable.
                db.execute("CREATE TABLE unexpected_halt_write (value TEXT)")
                db.execute("CREATE TRIGGER unexpected_halt_trigger AFTER UPDATE "
                           "ON book_meta WHEN NEW.key='halted' BEGIN INSERT INTO "
                           "unexpected_halt_write VALUES ('unexpected'); END")
                with self.assertRaisesRegex(ValueError, "HALT.*WRITE_MISMATCH"):
                    propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM unexpected_halt_write").fetchone(), (0,))
                self.assertFalse(book.terminal_halted())
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), expected)
                db.execute("DROP TRIGGER unexpected_halt_trigger")
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertFalse(db.in_transaction)
                self.assertTrue(book.terminal_halted())
                self.assertEqual(book.snapshot(), replace(reserved, halted=True))
                changes = db.total_changes
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(db.total_changes, changes)
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), expected)
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id=self.session)
            try:
                self.assertTrue(reopened.terminal_halted())
                self.assertEqual(reopened.snapshot(), replace(reserved, halted=True))
                self.assertEqual(equity_epoch_snapshot(reopened._db, **self.identity),
                                 expected)
            finally:
                reopened.close()
