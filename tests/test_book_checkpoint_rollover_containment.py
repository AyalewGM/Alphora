"""Single-session book containment; no operational rollover authorization."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint


class BookCheckpointRolloverContainmentTests(unittest.TestCase):
    def test_book_cannot_roll_checkpoint_independently(self):
        for pending in (False, True):
            with self.subTest(pending=pending), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.db"
                book = OfflineReservations(path, session_id="2026-12-16")
                try:
                    if pending:
                        book.reserve_buy(
                            "pending", PaperAccount(D("100000"), D("100000"),
                                                   D("100000"), D("0"), "2026-12-16"),
                            BuyProposal("SPY", D("100"), D("50"), D("48"), D("0")),
                            reconciled=True)
                    book_before = book.snapshot()
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        store = SessionEquityCheckpoint(db)
                        state = store.bootstrap("2026-12-16", D("100000"),
                                                "a" * 64, proven_new_book=True)
                        state = store.observe(
                            session_id=state.session_id, equity=D("105000"),
                            receipt="b" * 64, expected_revision=state.revision,
                            reconciled=True, marks_verified=True)
                        args = dict(previous_session=state.session_id,
                                    next_session="2026-12-17",
                                    opening_equity=D("105000"),
                                    opening_receipt="c" * 64,
                                    expected_revision=state.revision,
                                    reconciled=True, zero_pending=True,
                                    verified_calendar=True)
                        dump_before = tuple(db.iterdump())
                        with self.assertRaisesRegex(
                                ValueError, "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                            store.rollover(**args)
                        self.assertFalse(db.in_transaction)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            with self.assertRaisesRegex(
                                    ValueError, "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                                store._rollover_in_transaction(**args)
                        finally:
                            db.execute("ROLLBACK")
                        self.assertEqual(store.snapshot(), state)
                        self.assertEqual(tuple(db.iterdump()), dump_before)
                    self.assertEqual(book.snapshot(), book_before)
                finally:
                    book.close()
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(SessionEquityCheckpoint(db).snapshot(), state)
                    self.assertEqual(tuple(db.iterdump()), dump_before)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                reopened = OfflineReservations(path, session_id="2026-12-16",
                                               storage_mode="reopen")
                try:
                    self.assertEqual(reopened.snapshot(), book_before)
                finally:
                    reopened.close()

    def test_apparent_replay_with_book_catalog_evidence_is_blocked(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            store = SessionEquityCheckpoint(db)
            state = store.bootstrap("2026-12-16", D("100000"),
                                    "a" * 64, proven_new_book=True)
            state = store.observe(
                session_id=state.session_id, equity=D("105000"),
                receipt="b" * 64, expected_revision=state.revision,
                reconciled=True, marks_verified=True)
            args = dict(previous_session=state.session_id,
                        next_session="2026-12-17", opening_equity=D("105000"),
                        opening_receipt="c" * 64, expected_revision=state.revision,
                        reconciled=True, zero_pending=True, verified_calendar=True)
            opened = store.rollover(**args)
            self.assertEqual(store.rollover(**args), opened)
            # A malformed or partial enrollment marker cannot be mistaken
            # for absence. This is a synthetic catalog fixture, not enrollment.
            db.execute("CREATE TABLE BOOK_EQUITY_ENROLLMENT (unexpected TEXT)")
            before = tuple(db.iterdump())
            with self.assertRaisesRegex(
                    ValueError, "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                store.rollover(**args)
            self.assertEqual(store.snapshot(), opened)
            self.assertEqual(tuple(db.iterdump()), before)
