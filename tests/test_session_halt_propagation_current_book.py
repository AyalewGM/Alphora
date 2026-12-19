"""Current-book halt bridge; no dispatch or operational rollover claim."""
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import equity_epoch_snapshot
from alphora.session_halt_propagation import (
    propagate_committed_checkpoint_halt, reject_current_book_checkpoint_buy_veto,
)


class SessionHaltPropagationCurrentBookTests(unittest.TestCase):
    session = "2026-11-02"
    identity = dict(authority_id="a" * 64, account_digest="b" * 64, generation=1)

    def test_propagation_retains_pending_cash_and_guard_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=self.session)
            try:
                db = book._db
                cp = SessionEquityCheckpoint(db)
                cp.bootstrap(self.session, D(100000), "c" * 64,
                             proven_new_book=True)
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                proposal = BuyProposal("SPY", D(100), D(40), D(39))
                reserved = book.reserve_buy("pending", account, proposal,
                                             reconciled=True)
                self.assertEqual(reserved.reserved_cash, D(4000))
                token = book.begin_reconciliation()
                self.assertIsNotNone(token)
                args = dict(session_id=self.session, equity=D(98000),
                            receipt="d" * 64, expected_revision=0,
                            reconciled=True, marks_verified=True)
                self.assertTrue(cp.observe(**args).halted)
                expected = equity_epoch_snapshot(db, **self.identity)
                self.assertEqual(book._meta("halted"), "0")
                self.assertEqual(book._guard_state(), ("CHECKING", token))
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(book._meta("halted"), "1")
                self.assertEqual(book._guard_state(), ("CHECKING", token))
                self.assertEqual(book.snapshot(), replace(reserved, halted=True))
                changes = db.total_changes
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(db.total_changes, changes)
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), expected)
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id=self.session)
            try:
                self.assertEqual(reopened._meta("halted"), "1")
                self.assertEqual(reopened._guard_state(), ("CHECKING", token))
                # A subsequent legitimate guard completion cannot clear the
                # independently persisted loss veto.
                reopened.finish_reconciliation(token, fatal=False)
                self.assertTrue(reopened.snapshot().halted)
                for intent in ("pending", "new"):
                    with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                        reopened.reserve_buy(intent, account, proposal, reconciled=True)
                self.assertEqual(reopened.snapshot(), replace(reserved, halted=True))
                self.assertEqual(equity_epoch_snapshot(reopened._db, **self.identity),
                                 expected)
            finally:
                reopened.close()

    def test_rejects_speculative_halt_and_rolls_back_unexpected_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = OfflineReservations(Path(tmp) / "book.sqlite",
                                       session_id=self.session)
            try:
                db = book._db
                cp = SessionEquityCheckpoint(db)
                cp.bootstrap(self.session, D(100000), "c" * 64,
                             proven_new_book=True)
                before = book.snapshot()
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_NOT_HALTED"):
                    propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(book.snapshot(), before)
                args = dict(session_id=self.session, equity=D(98000),
                            receipt="d" * 64, expected_revision=0,
                            reconciled=True, marks_verified=True)
                db.execute("BEGIN IMMEDIATE")
                try:
                    self.assertTrue(cp.observe(**args).halted)
                    with self.assertRaisesRegex(ValueError, "SEPARATE_TRANSACTION"):
                        propagate_committed_checkpoint_halt(book, **self.identity)
                finally:
                    db.rollback()
                self.assertFalse(cp.snapshot().halted)
                self.assertTrue(cp.observe(**args).halted)
                expected = equity_epoch_snapshot(db, **self.identity)
                db.execute("CREATE TABLE unexpected_halt_write (value TEXT)")
                db.execute("CREATE TRIGGER unexpected_halt_trigger AFTER UPDATE "
                           "ON book_meta WHEN NEW.key='halted' BEGIN INSERT INTO "
                           "unexpected_halt_write VALUES ('unexpected'); END")
                with self.assertRaisesRegex(ValueError, "HALT_PROPAGATION_WRITE_MISMATCH"):
                    propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM unexpected_halt_write").fetchone(), (0,))
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), expected)
                self.assertFalse(db.in_transaction)
                db.execute("DROP TRIGGER unexpected_halt_trigger")
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(book.snapshot(), replace(before, halted=True))
            finally:
                book.close()

    def test_locked_checkpoint_veto_before_bridge_after_hard_process_death(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=self.session)
            try:
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                proposal = BuyProposal("SPY", D(100), D(40), D(39))
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_OWNER_REQUIRED"):
                    reject_current_book_checkpoint_buy_veto(book)
                with book._write():
                    reject_current_book_checkpoint_buy_veto(book)  # legacy
                cp = SessionEquityCheckpoint(book._db)
                cp.bootstrap(self.session, D(100000), "c" * 64,
                             proven_new_book=True)
                with book._write():
                    reject_current_book_checkpoint_buy_veto(book)  # enrolled
                book.reserve_buy("pending", account, proposal, reconciled=True)
                before = book.snapshot()
            finally:
                book.close()
            script = """
import os, sys
from decimal import Decimal as D
from alphora.reservations import OfflineReservations
from alphora.session_equity import SessionEquityCheckpoint
book = OfflineReservations(sys.argv[1], session_id=sys.argv[2])
state = SessionEquityCheckpoint(book._db).observe(
    session_id=sys.argv[2], equity=D(98000), receipt="d"*64,
    expected_revision=0, reconciled=True, marks_verified=True)
if not state.halted or book._db.in_transaction:
    raise RuntimeError("halt not durable")
os._exit(73)
"""
            result = subprocess.run([sys.executable, "-c", script, str(path),
                                     self.session], capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 73, result.stderr.decode())
            reopened = OfflineReservations(path, session_id=self.session)
            try:
                self.assertEqual(reopened._guard_state()[0], "CLEAR")
                self.assertEqual(reopened._meta("halted"), "0")
                self.assertEqual(reopened.snapshot(), before)
                self.assertTrue(SessionEquityCheckpoint(reopened._db).snapshot().halted)
                # Exercise the exact read-only gate that the common owner must
                # call before either a new intent or an idempotent retry.
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_HALTED"):
                    with reopened._write():
                        reject_current_book_checkpoint_buy_veto(reopened)
                        self.fail("owner continued past checkpoint veto")
                self.assertEqual(reopened.snapshot(), before)
                self.assertEqual(reopened._meta("halted"), "0")
                # Actual public reservation paths, not just helper invocation.
                rows = reopened._raw_transaction_rows()
                for key, candidate in (("pending", proposal),
                                       ("new", BuyProposal("QQQ", D(100), D(40), D(39)))):
                    with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_HALTED"):
                        reopened.reserve_buy(key, account, candidate, reconciled=True)
                    self.assertEqual(reopened._raw_transaction_rows(), rows)
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_HALTED"):
                    with reopened.local_dispatch_fence():
                        self.fail("BUY reached local dispatch callback")
                with reopened.local_dispatch_fence(reduce_only=True):
                    self.assertTrue(reopened._db.in_transaction)
                self.assertEqual(reopened._raw_transaction_rows(), rows)
                self.assertFalse(reopened._db.in_transaction)
                propagate_committed_checkpoint_halt(reopened, **self.identity)
                self.assertEqual(reopened.snapshot(), replace(before, halted=True))
            finally:
                reopened.close()
