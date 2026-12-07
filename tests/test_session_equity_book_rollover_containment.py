"""Actual single-session book containment; no operational rollover authority."""
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.orders import OrderLedger
from alphora.paper_config import PaperRiskConfig
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint


class BookRolloverContainmentTests(unittest.TestCase):
    def test_book_checkpoint_cannot_advance_in_isolation(self):
        session = "2026-11-02"
        for pending in (False, True):
            with self.subTest(pending=pending), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.sqlite"
                book = OfflineReservations(path, session_id=session)
                try:
                    db = book._db
                    cp = SessionEquityCheckpoint(db)
                    cp.bootstrap(session, D("100000"), "a" * 64,
                                 proven_new_book=True)
                    if pending:
                        account = PaperAccount(D("100000"), D("100000"),
                                               D("100000"), D("0"), session)
                        book.reserve_buy("pending", account,
                                         BuyProposal("SPY", D(100), D(40), D(39)),
                                         reconciled=True)
                    marked = cp.observe(session_id=session, equity=D("100000"),
                                        receipt="b" * 64, expected_revision=0,
                                        reconciled=True, marks_verified=True)
                    before = book.snapshot()
                    self.assertEqual(before.reserved_cash,
                                     D(4000) if pending else D(0))
                    dump = tuple(db.iterdump())
                    request = dict(previous_session=session, next_session="2026-11-03",
                                   opening_equity=D("100000"), opening_receipt="c" * 64,
                                   opening_source_receipt="d" * 64,
                                   expected_revision=marked.revision, reconciled=True,
                                   zero_pending=True, verified_calendar=True)
                    # Even an otherwise locally valid transition, with all
                    # asserted flags, cannot advance only the checkpoint.
                    with self.assertRaisesRegex(ValueError,
                                                "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                        cp.rollover(**request)
                    # Catching the rejection under an outer book transaction
                    # must not leak any partial writes into its commit.
                    with book._write():
                        with self.assertRaisesRegex(ValueError,
                                                    "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                            cp.rollover(**request)
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(tuple(db.iterdump()), dump)
                    self.assertEqual(book.snapshot(), before)
                    self.assertEqual(cp.snapshot(), marked)
                finally:
                    book.close()
                reopened = OfflineReservations(path, session_id=session)
                try:
                    self.assertEqual(reopened.snapshot(), before)
                    self.assertEqual(SessionEquityCheckpoint(reopened._db).snapshot(), marked)
                    self.assertEqual(tuple(reopened._db.iterdump()), dump)
                finally:
                    reopened.close()

    def test_halted_book_and_apparent_replay_cannot_advance(self):
        session = "2026-11-02"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=session)
            try:
                cp = SessionEquityCheckpoint(book._db)
                cp.bootstrap(session, D("100000"), "a" * 64,
                             proven_new_book=True)
                halted = cp.observe(session_id=session, equity=D("98000"),
                                    receipt="b" * 64, expected_revision=0,
                                    reconciled=True, marks_verified=True)
                self.assertTrue(halted.halted)
                dump = tuple(book._db.iterdump())
                before = book.snapshot()
                for previous, following, amount, receipt, revision in (
                    (session, "2026-11-03", D("98000"), "c" * 64, halted.revision),
                    ("2026-10-30", session, D("100000"), "a" * 64, 0),
                ):
                    with self.subTest(previous=previous, following=following):
                        with self.assertRaisesRegex(ValueError,
                                                    "^BOOK_ROLLOVER_REQUIRES_COMMON_OWNER$"):
                            cp.rollover(previous_session=previous, next_session=following,
                                        opening_equity=amount, opening_receipt=receipt,
                                        opening_source_receipt="d" * 64,
                                        expected_revision=revision, reconciled=True,
                                        zero_pending=True, verified_calendar=True)
                self.assertEqual(cp.snapshot(), halted)
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(tuple(book._db.iterdump()), dump)
            finally:
                book.close()
            reopened = OfflineReservations(path, session_id=session)
            try:
                self.assertEqual(SessionEquityCheckpoint(reopened._db).snapshot(), halted)
                self.assertEqual(reopened.snapshot(), before)
                self.assertEqual(tuple(reopened._db.iterdump()), dump)
            finally:
                reopened.close()

    def test_competing_rollover_during_actual_book_admission(self):
        session = "2026-11-02"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            book = OfflineReservations(path, session_id=session)
            other = sqlite3.connect(path, timeout=0, isolation_level=None)
            try:
                cp = SessionEquityCheckpoint(book._db)
                cp.bootstrap(session, D("100000"), "a" * 64,
                             proven_new_book=True)
                marked = cp.observe(session_id=session, equity=D("100000"),
                                    receipt="b" * 64, expected_revision=0,
                                    reconciled=True, marks_verified=True)
                competing = SessionEquityCheckpoint(other)
                request = dict(previous_session=session, next_session="2026-11-03",
                               opening_equity=D("100000"), opening_receipt="c" * 64,
                               opening_source_receipt="d" * 64,
                               expected_revision=marked.revision, reconciled=True,
                               zero_pending=True, verified_calendar=True)
                outcomes = []

                # Trace the actual reservation INSERT with a distinct connection.
                # Capture exceptions explicitly: SQLite swallows trace exceptions.
                def contend(sql):
                    if sql.lstrip().upper().startswith("INSERT INTO BUY_INTENTS"):
                        try:
                            competing.rollover(**request)
                        except Exception as exc:
                            outcomes.append(exc)
                        else:
                            outcomes.append(None)

                book._db.set_trace_callback(contend)
                try:
                    account = PaperAccount(D("100000"), D("100000"),
                                           D("100000"), D("0"), session)
                    reserved = book.reserve_buy("competing", account,
                                                BuyProposal("SPY", D(100), D(40), D(39)),
                                                reconciled=True)
                finally:
                    book._db.set_trace_callback(None)
                self.assertTrue(outcomes)
                for outcome in outcomes:
                    self.assertIsInstance(outcome, sqlite3.OperationalError)
                    self.assertIn("locked", str(outcome).lower())
                self.assertFalse(other.in_transaction)
                self.assertEqual(reserved.reserved_cash, D(4000))
                dump = tuple(book._db.iterdump())
                # Once the writer releases the lock, the same request is still
                # rejected by the enrolled-book guard, not silently retried.
                with self.assertRaisesRegex(ValueError,
                                            "^BOOK_ROLLOVER_REQUIRES_COMMON_OWNER$"):
                    competing.rollover(**request)
                self.assertEqual(competing.snapshot(), marked)
                self.assertEqual(book.snapshot(), reserved)
                self.assertEqual(tuple(book._db.iterdump()), dump)
            finally:
                other.close()
                book.close()
            reopened = OfflineReservations(path, session_id=session)
            try:
                self.assertEqual(reopened.snapshot(), reserved)
                self.assertEqual(SessionEquityCheckpoint(reopened._db).snapshot(), marked)
                self.assertEqual(tuple(reopened._db.iterdump()), dump)
            finally:
                reopened.close()

    def test_checkpoint_enrollment_requires_book_session_capital_and_policy(self):
        session = "2026-11-02"
        with tempfile.TemporaryDirectory() as tmp:
            book = OfflineReservations(Path(tmp) / "book.sqlite", session_id=session)
            try:
                db = book._db
                cp = SessionEquityCheckpoint(db)
                before = tuple(db.iterdump())
                for sid, amount, policy in (
                    ("2026-11-03", D(100000), PaperRiskConfig()),
                    (session, D(95000), PaperRiskConfig(starting_equity_usd=D(95000))),
                    (session, D(100000), PaperRiskConfig(daily_loss_fraction=D("0.01"))),
                ):
                    with self.subTest(sid=sid, amount=amount, policy=policy):
                        with self.assertRaisesRegex(ValueError,
                                                    "^BOOK_EQUITY_SESSION_POLICY_MISMATCH$"):
                            cp.bootstrap(sid, amount, "a" * 64,
                                         proven_new_book=True, policy=policy)
                        self.assertEqual(tuple(db.iterdump()), before)
                        self.assertFalse(db.in_transaction)
                valid = cp.bootstrap(session, D(100000), "a" * 64,
                                     proven_new_book=True)
                self.assertEqual(cp.snapshot(), valid)
            finally:
                book.close()

    def test_book_checkpoint_rejects_persisted_identity_disagreement(self):
        session = "2026-11-02"
        with tempfile.TemporaryDirectory() as tmp:
            book = OfflineReservations(Path(tmp) / "book.sqlite", session_id=session)
            try:
                db = book._db
                cp = SessionEquityCheckpoint(db)
                valid = cp.bootstrap(session, D(100000), "a" * 64,
                                     proven_new_book=True)
                for key, value in (("session_id", "2026-11-03"),
                                   ("starting_cash", "95000"),
                                   ("starting_cash", "not-money"),
                                   ("risk_policy", "invalid")):
                    with self.subTest(key=key, value=value):
                        previous = db.execute("SELECT value FROM book_meta WHERE key=?",
                                              (key,)).fetchone()[0]
                        db.execute("UPDATE book_meta SET value=? WHERE key=?", (value, key))
                        before = tuple(db.iterdump())
                        with self.assertRaisesRegex(ValueError,
                                                    "^BOOK_EQUITY_SESSION_POLICY_MISMATCH$"):
                            cp.snapshot()
                        with self.assertRaisesRegex(ValueError,
                                                    "^BOOK_EQUITY_SESSION_POLICY_MISMATCH$"):
                            cp.observe(session_id=session, equity=D(98000),
                                       receipt="b" * 64, expected_revision=0,
                                       reconciled=True, marks_verified=True)
                        self.assertEqual(tuple(db.iterdump()), before)
                        self.assertFalse(db.in_transaction)
                        db.execute("UPDATE book_meta SET value=? WHERE key=?", (previous, key))
                        self.assertEqual(cp.snapshot(), valid)
            finally:
                book.close()

    def test_fresh_enrollment_rejects_prior_book_activity_after_restart(self):
        session = "2026-11-02"
        for prior in ("pending", "cancelled", "partial_fill", "halted", "checking", "fatal"):
            with self.subTest(prior=prior), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.sqlite"
                book = OfflineReservations(path, session_id=session)
                try:
                    if prior in ("pending", "cancelled", "partial_fill"):
                        account = PaperAccount(D(100000), D(100000), D(100000),
                                               D(0), session)
                        book.reserve_buy("previous", account,
                                         BuyProposal("SPY", D(100), D(40), D(39)),
                                         reconciled=True)
                        if prior == "cancelled":
                            book.cancel_remaining("previous")
                            self.assertEqual(book.snapshot().reserved_cash, D(0))
                        elif prior == "partial_fill":
                            book.record_hypothetical_fill("previous", "fill", 5, D(40))
                    elif prior == "halted":
                        book.halt()
                    else:
                        token = book.begin_reconciliation()
                        if prior == "fatal":
                            book.finish_reconciliation(token, fatal=True)
                    original = book.snapshot()
                finally:
                    book.close()
                reopened = OfflineReservations(path, session_id=session)
                try:
                    self.assertEqual(reopened.snapshot(), original)
                    before = tuple(reopened._db.iterdump())
                    cp = SessionEquityCheckpoint(reopened._db)
                    for outer in (False, True):
                        if outer:
                            with reopened._write():
                                with self.assertRaisesRegex(ValueError,
                                                            "^FRESH_BOOK_EVIDENCE_REQUIRED$"):
                                    cp.bootstrap(session, D(100000), "a" * 64,
                                                 proven_new_book=True)
                        else:
                            with self.assertRaisesRegex(ValueError,
                                                        "^FRESH_BOOK_EVIDENCE_REQUIRED$"):
                                cp.bootstrap(session, D(100000), "a" * 64,
                                             proven_new_book=True)
                        self.assertFalse(reopened._db.in_transaction)
                        self.assertEqual(tuple(reopened._db.iterdump()), before)
                        self.assertEqual(reopened.snapshot(), original)
                finally:
                    reopened.close()

    def test_fresh_enrollment_checks_colocated_ledger_history_and_identity(self):
        session = "2026-11-02"
        for scenario in ("empty", "created", "sent", "wrong_session", "partial_schema",
                         "residual_sequence"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "combined.sqlite"
                book = OfflineReservations(path, session_id=session)
                ledger = None
                try:
                    if scenario == "partial_schema":
                        book._db.execute("CREATE TABLE ledger_meta (key TEXT, value TEXT)")
                    else:
                        ledger = OrderLedger(path, session_id=(
                            "2026-11-03" if scenario == "wrong_session" else session))
                        if scenario in ("created", "sent", "residual_sequence"):
                            now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
                            ledger.create("a" * 64, symbol="SPY", side="BUY", qty=1,
                                          limit_price=D(40), stop_price=D(39), now=now)
                            if scenario == "sent":
                                ledger.mark_sent("a" * 64, now=now)
                            elif scenario == "residual_sequence":
                                with ledger._write():
                                    ledger._db.execute("DELETE FROM order_events")
                                    ledger._db.execute("DELETE FROM orders")
                        ledger.close()
                        ledger = None
                finally:
                    if ledger is not None:
                        ledger.close()
                    book.close()
                book = OfflineReservations(path, session_id=session)
                try:
                    cp = SessionEquityCheckpoint(book._db)
                    before = tuple(book._db.iterdump())
                    if scenario == "empty":
                        enrolled = cp.bootstrap(session, D(100000), "b" * 64,
                                                proven_new_book=True)
                        self.assertEqual(cp.snapshot(), enrolled)
                    else:
                        with book._write():
                            with self.assertRaisesRegex(ValueError,
                                                        "^FRESH_BOOK_EVIDENCE_REQUIRED$"):
                                cp.bootstrap(session, D(100000), "b" * 64,
                                             proven_new_book=True)
                        self.assertFalse(book._db.in_transaction)
                        self.assertEqual(tuple(book._db.iterdump()), before)
                finally:
                    book.close()
