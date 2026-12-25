"""Offline book guard publication regressions; no manager or adapter."""
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from alphora.reservations import OfflineReservations
from alphora.risk import PaperAccount


class GuardPublicationTests(unittest.TestCase):
    def test_guard_transitions_require_persisted_state_and_token(self):
        for transition in ("CHECKING", "FATAL", "CLEAR"):
            for fault in ("ignore", "reverse", "canonical"):
                with self.subTest(transition=transition, fault=fault):
                    with tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "book.sqlite"
                        book = OfflineReservations(path, session_id="2026-11-02")
                        token = None
                        try:
                            if transition != "CHECKING":
                                token = book.begin_reconciliation()
                            before = book.snapshot()
                            raw_before = book._db.execute(
                                "SELECT * FROM main.reconciliation_guard").fetchall()
                            if fault == "ignore":
                                book._db.execute(
                                    "CREATE TRIGGER fault BEFORE UPDATE ON reconciliation_guard "
                                    "BEGIN SELECT RAISE(IGNORE); END")
                            elif fault == "reverse":
                                book._db.execute(
                                    "CREATE TRIGGER fault AFTER UPDATE ON reconciliation_guard "
                                    "BEGIN UPDATE reconciliation_guard SET state=OLD.state, "
                                    "token=OLD.token WHERE id=OLD.id; END")
                            def invoke():
                                if transition == "CHECKING":
                                    return book.begin_reconciliation()
                                return book.finish_reconciliation(
                                    token, fatal=transition == "FATAL")
                            if fault == "canonical":
                                result = invoke()
                                expected = [(1, transition,
                                             result if transition == "CHECKING" else None)]
                                self.assertTrue(result if transition != "CLEAR" else result is False)
                            else:
                                with self.assertRaisesRegex(
                                        ValueError, "GUARD_POSTCONDITION_FAILED"):
                                    invoke()
                                expected = raw_before
                                self.assertEqual(book.snapshot(), before)
                            self.assertEqual(book._db.execute(
                                "SELECT * FROM main.reconciliation_guard").fetchall(), expected)
                        finally:
                            book.close()
                        reopened = OfflineReservations(
                            path, session_id="2026-11-02", storage_mode="reopen")
                        try:
                            self.assertEqual(reopened._db.execute(
                                "SELECT * FROM main.reconciliation_guard").fetchall(), expected)
                            self.assertEqual(reopened.reconciliation_guarded(),
                                             expected[0][1] != "CLEAR")
                            self.assertEqual(reopened.snapshot().cash, before.cash)
                            self.assertEqual(reopened.snapshot().pending, before.pending)
                        finally:
                            reopened.close()

    def test_rejected_checking_rolls_back_side_effect_before_fatal_latch(self):
        # A conditional trigger can corrupt CHECKING without affecting FATAL.
        # Retain the original refusal, rollback even a real cash change, and
        # persist the one-way local veto before returning to the caller.
        from alphora.risk import BuyProposal
        for initial_mode in ("DELETE", "WAL"):
            with self.subTest(initial_mode=initial_mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.sqlite"
                book = OfflineReservations(path, session_id="2026-11-02")
                try:
                    book._db.execute("PRAGMA journal_mode=" + initial_mode)
                    before = book.snapshot()
                    book._db.execute(
                        "CREATE TRIGGER fault AFTER UPDATE ON reconciliation_guard "
                        "WHEN NEW.state='CHECKING' BEGIN "
                        "UPDATE book_meta SET value='99999' WHERE key='cash'; END")
                    with self.assertRaisesRegex(ValueError, "^GUARD_POSTCONDITION_FAILED$"):
                        book.begin_reconciliation()
                    self.assertFalse(book._db.in_transaction)
                    self.assertEqual(book._db.execute(
                        "SELECT * FROM main.reconciliation_guard").fetchall(),
                        [(1, "FATAL", None)])
                    self.assertEqual(book.snapshot().cash, before.cash)
                    self.assertEqual(book.snapshot().pending, before.pending)
                    book._db.execute("DROP TRIGGER fault")
                finally:
                    book.close()
                reopened = OfflineReservations(
                    path, session_id="2026-11-02", storage_mode="reopen")
                try:
                    self.assertTrue(reopened.reconciliation_guarded())
                    self.assertTrue(reopened.snapshot().halted)
                    self.assertEqual(reopened.snapshot().cash, before.cash)
                    self.assertIsNone(reopened.begin_reconciliation())
                    self.assertTrue(reopened.finish_reconciliation(None, fatal=False))
                    account = PaperAccount(D("100000"), D("100000"),
                                           D("100000"), D("0"), "2026-11-02")
                    with self.assertRaisesRegex(ValueError, "^PAPER_BOOK_HALTED$"):
                        reopened.reserve_buy("new-intent", account,
                            BuyProposal("SPY", D("20"), D("50"), D("48")),
                            reconciled=True)
                    with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                        with reopened.local_new_sell_intent_fence():
                            self.fail("local FATAL did not fence new SELL")
                    self.assertEqual(reopened.snapshot().pending, before.pending)
                finally:
                    reopened.close()

    def test_temp_guard_cannot_shadow_durable_fatal_or_absorb_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id="2026-11-02")
            try:
                book._db.execute(
                    "CREATE TEMP TABLE reconciliation_guard AS "
                    "SELECT * FROM main.reconciliation_guard")
                token = book.begin_reconciliation()
                self.assertEqual(book._db.execute(
                    "SELECT * FROM main.reconciliation_guard").fetchall(),
                    [(1, "CHECKING", token)])
                self.assertTrue(book.finish_reconciliation(token, fatal=True))
                self.assertEqual(book._db.execute(
                    "SELECT * FROM temp.reconciliation_guard").fetchall(),
                    [(1, "CLEAR", None)])
                self.assertTrue(book.reconciliation_guarded())
                self.assertTrue(book.snapshot().halted)
                self.assertIsNone(book.begin_reconciliation())
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id="2026-11-02")
            try:
                self.assertTrue(reopened.reconciliation_guarded())
            finally:
                reopened.close()

    def test_temp_halt_cannot_skip_daily_loss_or_hide_durable_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id="2026-11-02")
            try:
                book._db.execute(
                    "CREATE TEMP TABLE book_meta AS SELECT * FROM main.book_meta")
                book._db.execute("UPDATE temp.book_meta SET value='1' WHERE key='halted'")
                self.assertFalse(book.snapshot().halted)
                account = PaperAccount(D("98000"), D("100000"),
                                       D("100000"), D("-2000"), "2026-11-02")
                self.assertTrue(book.observe_daily_loss(account, reconciled=True).halted)
                self.assertEqual(book._db.execute(
                    "SELECT value FROM main.book_meta WHERE key='halted'").fetchall(), [("1",)])
                book._db.execute("UPDATE temp.book_meta SET value='0' WHERE key='halted'")
                self.assertTrue(book.snapshot().halted)
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id="2026-11-02")
            try:
                self.assertTrue(reopened.snapshot().halted)
            finally:
                reopened.close()
