"""Actual offline book guard side-effect regressions (#42).

No broker, dispatch, or operational authority; independent continuity remains
a separate requirement.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal as D

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


SESSION = "2026-11-02"


class GuardSideEffectTests(unittest.TestCase):
    def test_guard_write_rejects_unrelated_book_mutation(self):
        cases = (
            ("CHECKING", "UPDATE book_meta SET value='99999' WHERE key='cash'"),
            ("FATAL", "UPDATE buy_intents SET status='CANCELLED' WHERE id='pending'"),
            ("CLEAR", "UPDATE book_meta SET value='0' WHERE key='halted'"),
            ("CHECKING", "UPDATE book_meta SET value=value WHERE key='cash'"),
        )
        for transition, statement in cases:
            with self.subTest(transition=transition, statement=statement):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "book.sqlite"
                    book = OfflineReservations(path, session_id=SESSION)
                    try:
                        account = PaperAccount(D("100000"), D("100000"),
                                               D("100000"), D("0"), SESSION)
                        book.reserve_buy("pending", account,
                                         BuyProposal("SPY", D("20"), D("50"), D("48")),
                                         reconciled=True)
                        token = None
                        if transition != "CHECKING":
                            token = book.begin_reconciliation()
                        if transition == "CLEAR":
                            book.halt()
                        before = book.snapshot()
                        raw_before = book._raw_transaction_rows()
                        book._db.execute(
                            "CREATE TRIGGER guard_side_effect AFTER UPDATE ON reconciliation_guard "
                            f"WHEN NEW.state='{transition}' BEGIN {statement}; END")
                        with self.assertRaisesRegex(ValueError, "GUARD_POSTCONDITION_FAILED"):
                            if transition == "CHECKING":
                                book.begin_reconciliation()
                            else:
                                book.finish_reconciliation(token, fatal=transition == "FATAL")
                        self.assertEqual(book._raw_transaction_rows(), raw_before)
                        self.assertEqual(book.snapshot(), before)
                    finally:
                        book.close()
                    reopened = OfflineReservations(path, session_id=SESSION, storage_mode="reopen")
                    try:
                        self.assertEqual(reopened._raw_transaction_rows(), raw_before)
                        self.assertEqual(reopened.snapshot(), before)
                        if transition != "CHECKING":
                            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                                with reopened.local_dispatch_fence():
                                    self.fail("guarded book opened a local dispatch fence")
                    finally:
                        reopened.close()

    def test_canonical_guard_transitions_preserve_pending_and_halt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.sqlite"
            book = OfflineReservations(path, session_id=SESSION)
            try:
                account = PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), SESSION)
                book.reserve_buy("pending", account, BuyProposal("SPY", D("20"), D("50"), D("48")),
                                 reconciled=True)
                book.halt()
                before = book.snapshot()
                token = book.begin_reconciliation()
                self.assertFalse(book.finish_reconciliation(token, fatal=False))
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(book._meta("halted"), "1")
                self.assertTrue(book.finish_reconciliation(None, fatal=True))
                self.assertEqual(book.snapshot(), before)
            finally:
                book.close()
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT state,token FROM reconciliation_guard").fetchone(),
                                 ("FATAL", None))
                self.assertEqual(db.execute("SELECT value FROM book_meta WHERE key='halted'").fetchone(),
                                 ("1",))
