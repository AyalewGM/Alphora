"""Synthetic persisted halt propagation; not operational OMS acceptance."""
from dataclasses import replace
from decimal import Decimal as D
import hashlib
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import (
    equity_epoch_snapshot, equity_history_digest, commit_session_loss_observation,
)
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
                before = equity_epoch_snapshot(db, **self.identity)
                expected = commit_session_loss_observation(
                    db, before, equity=args["equity"], receipt=args["receipt"],
                    reconciled=True, marks_verified=True, **self.identity)
                self.assertTrue(expected.state.halted)
                self.assertEqual(expected, equity_epoch_snapshot(db, **self.identity))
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


    def test_process_death_between_halt_commits_rejects_stale_reservation(self):
        # Cold child commits the loss and exits without cleanup or propagation.
        child_code = """
import os
import sys
from decimal import Decimal as D
from alphora.reservations import OfflineReservations
from alphora.session_equity import SessionEquityCheckpoint
book = OfflineReservations(sys.argv[1], session_id=sys.argv[2])
cp = SessionEquityCheckpoint(book._db)
state = cp.observe(session_id=sys.argv[2], equity=D(98000),
                   receipt='d' * 64, expected_revision=cp.snapshot().revision,
                   reconciled=True, marks_verified=True)
if not state.halted or book._db.in_transaction or book.terminal_halted():
    os._exit(74)
os._exit(73)
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.sqlite"
            account = PaperAccount(D(100000), D(100000), D(100000),
                                   D(0), self.session)
            proposal = BuyProposal("SPY", D(100), D(40), D(39))
            book = OfflineReservations(path, session_id=self.session)
            try:
                SessionEquityCheckpoint(book._db).bootstrap(
                    self.session, D(100000), "c" * 64, proven_new_book=True)
                reserved = book.reserve_buy("pending", account, proposal,
                                            reconciled=True)
            finally:
                book.close()
            child = subprocess.run(
                [sys.executable, "-c", child_code, str(path), self.session],
                capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
            book = OfflineReservations(path, session_id=self.session)
            try:
                expected = equity_epoch_snapshot(book._db, **self.identity)
                self.assertTrue(expected.state.halted)
                self.assertFalse(book.terminal_halted())
                self.assertEqual(book.snapshot(), reserved)
                # Both a new stale BUY and a previously reserved intent retry
                # must fail before the separate propagation commit.
                for intent, attempt in (
                    ("new", BuyProposal("QQQ", D(100), D(40), D(39))),
                    ("pending", proposal),
                ):
                    with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_HALTED"):
                        book.reserve_buy(intent, account, attempt, reconciled=True)
                    self.assertFalse(book._db.in_transaction)
                    self.assertEqual(book.snapshot(), reserved)
                    self.assertEqual(equity_epoch_snapshot(
                        book._db, **self.identity), expected)
                propagate_committed_checkpoint_halt(book, **self.identity)
                self.assertEqual(book.snapshot(), replace(reserved, halted=True))
            finally:
                book.close()
            book = OfflineReservations(path, session_id=self.session)
            try:
                self.assertTrue(book.terminal_halted())
                self.assertEqual(book.snapshot(), replace(reserved, halted=True))
                self.assertEqual(equity_epoch_snapshot(
                    book._db, **self.identity), expected)
            finally:
                book.close()

    def test_case_renamed_book_metadata_cannot_disable_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = OfflineReservations(Path(tmp) / "book.sqlite",
                                       session_id=self.session)
            try:
                db = book._db
                cp = SessionEquityCheckpoint(db)
                args = (self.session, D(100000), "c" * 64)
                db.execute("ALTER TABLE book_meta RENAME TO meta_intermediate")
                db.execute("ALTER TABLE meta_intermediate RENAME TO BOOK_META")
                # Actual book SQL still resolves the noncanonical name.
                before = book.snapshot()
                with self.assertRaisesRegex(ValueError, "BOOK_EQUITY_METADATA_SCHEMA_INVALID"):
                    cp.bootstrap(*args, proven_new_book=True)
                self.assertFalse(db.in_transaction)
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE name='session_equity_checkpoint'"
                ).fetchone())
                db.execute("ALTER TABLE BOOK_META RENAME TO meta_intermediate")
                db.execute("ALTER TABLE meta_intermediate RENAME TO book_meta")
                cp.bootstrap(*args, proven_new_book=True)
                self.assertEqual(cp.snapshot().revision, 0)
                # A missing witness must not be interpreted as standalone
                # merely because the book metadata is case-renamed.
                db.execute("DROP TABLE book_equity_enrollment")
                db.execute("ALTER TABLE book_meta RENAME TO meta_intermediate")
                db.execute("ALTER TABLE meta_intermediate RENAME TO BOOK_META")
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                for operation in (
                    cp.snapshot,
                    lambda: equity_epoch_snapshot(db, **self.identity),
                ):
                    with self.assertRaisesRegex(ValueError, "BOOK_EQUITY_METADATA_SCHEMA_INVALID"):
                        operation()
                    self.assertFalse(db.in_transaction)
                # The reservation writer has an earlier, stricter schema
                # veto. Assert its own reason, not the observer's reason.
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_SCHEMA_INVALID"):
                    book.reserve_buy(
                        "new", account, BuyProposal("SPY", D(100), D(40), D(39)),
                        reconciled=True)
                self.assertFalse(db.in_transaction)
                self.assertEqual(book.snapshot(), before)
            finally:
                book.close()

    def test_partial_checkpoint_schema_refuses_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = OfflineReservations(Path(tmp) / "book.sqlite",
                                       session_id=self.session)
            try:
                before = book.snapshot()
                book._db.execute("CREATE TABLE session_equity_marks (id INTEGER)")
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                with self.assertRaisesRegex(ValueError, "CHECKPOINT_BUY_SCHEMA_INVALID"):
                    book.reserve_buy("new", account,
                                     BuyProposal("SPY", D(100), D(40), D(39)),
                                     reconciled=True)
                self.assertEqual(book.snapshot(), before)
                self.assertFalse(book._db.in_transaction)
            finally:
                book.close()

    def test_book_enrollment_refuses_checkpoint_only_deletion_or_rollback(self):
        for damage in ("delete", "restore", "witness_delete",
                       "witness_case_delete", "witness_case", "witness_extra"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "book.sqlite"
                book = OfflineReservations(path, session_id=self.session)
                account = PaperAccount(D(100000), D(100000), D(100000),
                                       D(0), self.session)
                proposal = BuyProposal("SPY", D(100), D(40), D(39))
                try:
                    db = book._db
                    cp = SessionEquityCheckpoint(db)
                    cp.bootstrap(self.session, D(100000), "c" * 64,
                                 proven_new_book=True)
                    before = book.reserve_buy("pending", account, proposal,
                                              reconciled=True)
                    cp.observe(session_id=self.session, equity=D(98000),
                               receipt="d" * 64, expected_revision=0,
                               reconciled=True, marks_verified=True)
                    self.assertFalse(book.terminal_halted())
                    self.assertEqual(db.execute(
                        "SELECT revision,halted FROM book_equity_enrollment"
                    ).fetchone(), (1, 1))
                    self.assertTrue(cp.snapshot().halted)
                    self.assertTrue(equity_epoch_snapshot(db, **self.identity).state.halted)
                    db.execute("BEGIN IMMEDIATE")
                    if damage == "witness_delete":
                        db.execute("DROP TABLE main.book_equity_enrollment")
                    elif damage == "witness_extra":
                        db.execute("CREATE INDEX witness_extra ON book_equity_enrollment(revision)")
                    elif damage in ("witness_case", "witness_case_delete"):
                        db.execute("ALTER TABLE book_equity_enrollment RENAME TO witness_intermediate")
                        db.execute("ALTER TABLE witness_intermediate RENAME TO BOOK_EQUITY_ENROLLMENT")
                        # SQLite can still resolve the canonical spelling.
                        self.assertEqual(db.execute(
                            "SELECT revision,halted FROM book_equity_enrollment"
                        ).fetchone(), (1, 1))
                        if damage == "witness_case_delete":
                            for name, in db.execute(
                                    "SELECT name FROM main.sqlite_master WHERE type='table' "
                                    "AND name GLOB 'session_equity_*'").fetchall():
                                db.execute(f'DROP TABLE "{name}"')
                    elif damage == "delete":
                        for name, in db.execute(
                                "SELECT name FROM main.sqlite_master WHERE type='table' "
                                "AND name GLOB 'session_equity_*'").fetchall():
                            db.execute(f'DROP TABLE "{name}"')
                    else:
                        for name in ("session_equity_marks_no_delete",
                                     "session_equity_halts_no_delete"):
                            sql, = db.execute(
                                "SELECT sql FROM main.sqlite_master WHERE name=?",
                                (name,)).fetchone()
                            db.execute(f'DROP TRIGGER "{name}"')
                            table = ("session_equity_marks" if "marks" in name
                                     else "session_equity_halt_events")
                            db.execute(f'DELETE FROM "{table}"')
                            db.execute(sql)
                        db.execute("UPDATE session_equity_checkpoint SET "
                                   "last_equity=opening_equity,last_mark_receipt=NULL,"
                                   "revision=0,observations=0,halted=0")
                    db.commit()
                finally:
                    book.close()
                book = OfflineReservations(path, session_id=self.session)
                try:
                    expected = {
                        "delete": "CHECKPOINT_BUY_ENROLLED_SCHEMA_MISSING",
                        "restore": "BOOK_EQUITY_ENROLLMENT_MISMATCH",
                        "witness_delete": "BOOK_EQUITY_ENROLLMENT_MISSING",
                        "witness_case_delete": "BOOK_EQUITY_ENROLLMENT_SCHEMA_INVALID",
                        "witness_case": "BOOK_EQUITY_ENROLLMENT_SCHEMA_INVALID",
                        "witness_extra": "BOOK_EQUITY_ENROLLMENT_SCHEMA_INVALID",
                    }[damage]
                    # No observer may report an apparently active state or
                    # produce a usable history digest from damaged enrollment.
                    for read in (
                        SessionEquityCheckpoint(book._db).snapshot,
                        lambda: equity_epoch_snapshot(book._db, **self.identity),
                        lambda: equity_history_digest(book._db, **self.identity),
                    ):
                        with self.assertRaises(ValueError) as failure:
                            read()
                        if damage not in ("delete", "witness_case_delete"):
                            self.assertIn(expected, str(failure.exception))
                        self.assertFalse(book._db.in_transaction)
                    for intent in ("new", "pending"):
                        with self.assertRaisesRegex(ValueError, expected):
                            book.reserve_buy(intent, account, proposal, reconciled=True)
                    self.assertEqual(book.snapshot(), before)
                    self.assertFalse(book._db.in_transaction)
                finally:
                    book.close()
