"""Offline schema-cutover rehearsals for #42; NOT an application migration.

DDL here is test-only. An independently retained predecessor/successor
authority record and a common financial transaction owner are still required.
"""
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint


_ADD = ("ALTER TABLE main.session_equity_rollovers "
        "ADD COLUMN opening_source_receipt TEXT")
_DROP = ("ALTER TABLE main.session_equity_rollovers "
         "DROP COLUMN opening_source_receipt")
_TABLES = (
    ("session_equity_checkpoint", "id"),
    ("session_equity_genesis", "id"),
    ("session_equity_marks", "revision"),
    ("session_equity_rollovers", "ordinal"),
    ("session_equity_halt_events", "session_id"),
)


def _rows(db, tables=_TABLES):
    result = []
    for table, order in tables:
        # Only internally defined table/order names; compare exact raw values.
        columns = ("ordinal,previous_session,next_session,previous_mark_receipt,"
                   "opening_receipt,opening_equity,revision"
                   if table == "session_equity_rollovers" else "*")
        result.append(tuple(db.execute(
            f"SELECT {columns} FROM main.{table} ORDER BY {order}")))
    return tuple(result)


def _connect(path):
    return sqlite3.connect(path, isolation_level=None)


class LegacyMigrationRehearsalTests(unittest.TestCase):
    def test_interrupted_schema_cutover_and_unknown_history_after_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite"
            db = _connect(path)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                store.rollover(previous_session="2026-11-02",
                               next_session="2026-11-03",
                               opening_equity=D("105000"), opening_receipt="3"*64,
                               expected_revision=1, reconciled=True,
                               zero_pending=True, verified_calendar=True)
                expected = store.observe(
                    session_id="2026-11-03", equity=D("104999.99"),
                    receipt="4"*64, expected_revision=2, reconciled=True,
                    marks_verified=True)
                self.assertFalse(expected.halted)
                original = _rows(db)
                # Recreate the seven-column layout without inventing a source.
                db.execute(_DROP)
                legacy_schema = db.execute(
                    "SELECT sql FROM main.sqlite_master "
                    "WHERE name='session_equity_rollovers'").fetchone()
            finally:
                db.close()
            # Hard death after DDL, before COMMIT: the next process must see
            # the old schema, not a partially published compatibility change.
            child = subprocess.run(
                [sys.executable, "-c",
                 "import os,sqlite3,sys;"
                 "db=sqlite3.connect(sys.argv[1],isolation_level=None);"
                 "db.execute('PRAGMA synchronous=FULL');"
                 "db.execute('BEGIN IMMEDIATE');"
                 "db.execute(sys.argv[2]);os._exit(73)",
                 str(path), _ADD], timeout=20, capture_output=True)
            self.assertEqual(child.returncode, 73, child.stderr)
            db = _connect(path)
            try:
                self.assertEqual(db.execute(
                    "SELECT sql FROM main.sqlite_master "
                    "WHERE name='session_equity_rollovers'").fetchone(),
                    legacy_schema)
                self.assertEqual(_rows(db), original)
                with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                    SessionEquityCheckpoint(db).snapshot()
                db.execute("BEGIN IMMEDIATE")
                db.execute(_ADD)
                self.assertEqual(_rows(db), original)
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), expected)
                # Another reader still sees the predecessor schema in WAL.
                reader = _connect(path)
                try:
                    self.assertEqual(reader.execute(
                        "SELECT sql FROM main.sqlite_master "
                        "WHERE name='session_equity_rollovers'").fetchone(),
                        legacy_schema)
                finally:
                    reader.close()
                db.execute("COMMIT")
            finally:
                db.close()
            db = _connect(path)
            try:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), expected)
                self.assertEqual(_rows(db), original)
                self.assertEqual(db.execute(
                    "SELECT opening_source_receipt FROM "
                    "main.session_equity_rollovers").fetchall(), [(None,)])
                with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_HISTORY_UNKNOWN"):
                    store.rollover(previous_session="2026-11-03",
                                   next_session="2026-11-04",
                                   opening_equity=expected.last_equity,
                                   opening_receipt="5"*64, opening_source_receipt="6"*64,
                                   expected_revision=expected.revision,
                                   reconciled=True, zero_pending=True,
                                   verified_calendar=True)
                self.assertEqual(_rows(db), original)
                self.assertFalse(db.in_transaction)
            finally:
                db.close()

    def test_book_halt_guard_and_witness_survive_test_only_schema_cutover(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.sqlite"
            book = OfflineReservations(path, session_id="2026-11-02")
            try:
                # Enroll while the book is pristine. This remains a synthetic
                # fixture, not an authenticated enrollment or migration API.
                SessionEquityCheckpoint(book._db).bootstrap(
                    "2026-11-02", D("100000"), "1"*64, proven_new_book=True)
                # Preserve an actual partial synthetic fill and a live reservation,
                # rather than merely checking empty financial tables.
                account = PaperAccount(D("100000"), D("100000"),
                                       book.snapshot().cash, D("0"), "2026-11-02")
                proposal = BuyProposal("SPY", D("20"), D("50"), D("49"), D("0"))
                book.reserve_buy("legacy-partial", account, proposal, reconciled=True)
                book.record_hypothetical_fill("legacy-partial", "legacy-fill", 5, D("50"))
                funded = book.snapshot()
                self.assertEqual(funded.positions, (("SPY", 5, D("250")),))
                self.assertEqual(funded.pending, (("legacy-partial", "SPY", 15, D("750")),))
                self.assertEqual(funded.cash, D("99750"))
                self.assertEqual(funded.reserved_cash, D("750"))
                book.halt()
                book.begin_reconciliation()
                original_book = book.snapshot()
                self.assertTrue(original_book.halted)
            finally:
                book.close()
            tables = _TABLES + (
                ("book_meta", "key"), ("book_equity_enrollment", "id"),
                ("reconciliation_guard", "id"), ("buy_intents", "id"),
                ("hypothetical_fills", "id"), ("hypothetical_sells", "id"),
            )
            db = _connect(path)
            try:
                store = SessionEquityCheckpoint(db)
                halted = store.observe(session_id="2026-11-02", equity=D("98000"),
                                      receipt="2"*64, expected_revision=0,
                                      reconciled=True, marks_verified=True)
                self.assertTrue(halted.halted)
                original = _rows(db, tables)
                db.execute(_DROP)
            finally:
                db.close()
            db = _connect(path)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_ADD)
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), halted)
                self.assertEqual(_rows(db, tables), original)
                db.execute("ROLLBACK")
                with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                    SessionEquityCheckpoint(db).snapshot()
                self.assertEqual(_rows(db, tables), original)
                db.execute("BEGIN IMMEDIATE")
                db.execute(_ADD)
                db.execute("COMMIT")
            finally:
                db.close()
            db = _connect(path)
            try:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), halted)
                self.assertEqual(store.halt(), halted)
                self.assertEqual(_rows(db, tables), original)
                self.assertFalse(db.in_transaction)
            finally:
                db.close()
            book = OfflineReservations(path, session_id="2026-11-02")
            try:
                self.assertEqual(book.snapshot(), original_book)
                self.assertTrue(book.reconciliation_guarded())
            finally:
                book.close()

    def test_uncommitted_destructive_ddl_cannot_erase_known_source_after_death(self):
        # Negative rehearsal, not an authorization mechanism: a source-aware
        # database is NOT a legacy database. Never commit this destructive DDL.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known.sqlite"
            db = _connect(path)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                store.rollover(previous_session="2026-11-02",
                               next_session="2026-11-03",
                               opening_equity=D("105000"), opening_receipt="3"*64,
                               opening_source_receipt="4"*64, expected_revision=1,
                               reconciled=True, zero_pending=True, verified_calendar=True)
                expected = store.observe(session_id="2026-11-03", equity=D("102900"),
                                         receipt="5"*64, expected_revision=2,
                                         reconciled=True, marks_verified=True)
                self.assertTrue(expected.halted)
                original = tuple(db.iterdump())
                receipts = db.execute(
                    "SELECT opening_receipt,opening_source_receipt "
                    "FROM main.session_equity_rollovers ORDER BY ordinal").fetchall()
                self.assertEqual(receipts, [("3"*64, "4"*64)])
            finally:
                db.close()
            child = subprocess.run(
                [sys.executable, "-c",
                 "import os,sqlite3,sys;"
                 "db=sqlite3.connect(sys.argv[1],isolation_level=None);"
                 "db.execute('PRAGMA synchronous=FULL');"
                 "db.execute('BEGIN IMMEDIATE');"
                 "db.execute(sys.argv[2]);os._exit(73)",
                 str(path), _DROP], timeout=20, capture_output=True)
            self.assertEqual(child.returncode, 73, child.stderr)
            db = _connect(path)
            try:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), expected)
                self.assertEqual(tuple(db.iterdump()), original)
                self.assertEqual(db.execute(
                    "SELECT opening_receipt,opening_source_receipt "
                    "FROM main.session_equity_rollovers ORDER BY ordinal").fetchall(),
                    receipts)
                self.assertEqual(store.halt(), expected)
                self.assertFalse(db.in_transaction)
            finally:
                db.close()
