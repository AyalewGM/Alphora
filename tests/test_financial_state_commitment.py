"""Exact local state evidence; no authorization or broker calls."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_preflight import (
    _catalog, _financial_state_commitment_locked, _reference_financial_catalog,
    _require_financial_capacity_locked, _commitment_row, _FINANCIAL_COMMITMENT_VERSION,
)
import test_checkpoint_admission_pin_regressions as fixture


def read_commitment(db, expected):
    db.execute("BEGIN")
    try:
        return _financial_state_commitment_locked(db, expected)
    finally:
        db.execute("ROLLBACK")


class FinancialStateCommitmentTests(unittest.TestCase):
    def test_actual_writer_precommit_evidence_and_cold_restore(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                backup = Path(tmp) / "backup.db"
                fixture._create_financial_store(
                    path, session_id=fixture.SESSION,
                    venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                expected = _reference_financial_catalog(
                    session_id=fixture.SESSION, venue_config=fixture.CONFIG,
                    checkpoint_opening_receipt=fixture.OPENING)
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                     (journal.lower(),))
                    original = read_commitment(db, expected)
                    with closing(sqlite3.connect(backup)) as copy:
                        db.backup(copy)
                    pin = fixture.pin(db)
                    parts = fixture.components(db)
                    with self.assertRaisesRegex(RuntimeError, "synthetic abort"):
                        with fixture.owner(db, parts, pin) as tx:
                            self.assertEqual(tx.check(
                                _financial_state_commitment_locked, db, expected),
                                original)
                            fixture.admit(tx, parts)
                            staged = tx.check(
                                _financial_state_commitment_locked, db, expected)
                            self.assertNotEqual(staged, original)
                            raise RuntimeError("synthetic abort")
                    self.assertEqual(read_commitment(db, expected), original)
                    with fixture.owner(db, parts, pin) as tx:
                        fixture.admit(tx, parts)
                        committed = tx.check(
                            _financial_state_commitment_locked, db, expected)
                        self.assertNotEqual(committed, original)
                    self.assertEqual(read_commitment(db, expected), committed)
                identity = path.stat().st_dev, path.stat().st_ino
                with closing(fixture.connect(path, journal)) as db:
                    self.assertEqual(read_commitment(db, expected), committed)
                    with closing(sqlite3.connect(backup)) as copy:
                        copy.backup(db)
                    self.assertEqual((path.stat().st_dev, path.stat().st_ino),
                                     identity)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                     [("ok",)])
                # integrity_check may materialize a TEMP schema. Use a fresh
                # exclusively owned connection for the restored evidence.
                with closing(fixture.connect(path, journal)) as db:
                    restored = read_commitment(db, expected)
                    self.assertEqual(restored, original)
                    self.assertNotEqual(restored, committed)

    def test_order_independence_storage_types_and_multiplicity(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute('CREATE TABLE "exact""rows"(value)')
            expected = _catalog(db)
            rows = [(None,), (1,), ("1",), (b"1",), ("1.00",)]
            db.executemany('INSERT INTO "exact""rows" VALUES (?)', rows)
            baseline = read_commitment(db, expected)
            db.execute('DELETE FROM "exact""rows"')
            db.executemany('INSERT INTO "exact""rows" VALUES (?)', reversed(rows))
            self.assertEqual(read_commitment(db, expected), baseline)
            db.execute("PRAGMA reverse_unordered_selects=ON")
            self.assertEqual(read_commitment(db, expected), baseline)
            db.execute('INSERT INTO "exact""rows" VALUES (?)', ("1",))
            self.assertNotEqual(read_commitment(db, expected), baseline)
            db.execute('DELETE FROM "exact""rows"')
            db.executemany('INSERT INTO "exact""rows" VALUES (?)', rows[:-1])
            db.execute('INSERT INTO "exact""rows" VALUES (?)', ("1.0",))
            self.assertNotEqual(read_commitment(db, expected), baseline)
            db.execute('INSERT INTO "exact""rows" VALUES (?)', (1.25,))
            with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_STORAGE_TYPE"):
                read_commitment(db, expected)

    def test_requires_owned_snapshot_and_trusted_catalog(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE holds(id INTEGER PRIMARY KEY, amount TEXT)")
            expected = _catalog(db)
            with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED"):
                _financial_state_commitment_locked(db, expected)
            db.execute("CREATE TABLE unexpected(value)")
            with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                read_commitment(db, expected)
            db.execute("DROP TABLE unexpected")
            db.execute("ATTACH DATABASE ':memory:' AS other")
            with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED"):
                read_commitment(db, expected)
            db.execute("DETACH DATABASE other")
            db.row_factory = sqlite3.Row
            with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED"):
                read_commitment(db, expected)


    def test_evidence_budget_fails_closed_without_truncation(self):
        module = "alphora._financial_preflight."
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE a(value)")
            db.execute("CREATE TABLE b(value)")
            db.execute("INSERT INTO a VALUES ('alpha')")
            db.execute("INSERT INTO b VALUES ('beta')")
            expected = _catalog(db)
            baseline = read_commitment(db, expected)
            with patch(module + "_COMMITMENT_MAX_ROWS", 2):
                self.assertEqual(read_commitment(db, expected), baseline)
            with patch(module + "_COMMITMENT_MAX_ROWS", 1):
                with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                    read_commitment(db, expected)
            with patch(module + "_COMMITMENT_MAX_ENCODED_BYTES", 1):
                with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                    read_commitment(db, expected)
            db.execute("INSERT INTO b VALUES (?)", ("x" * 4096,))
            with patch(module + "_COMMITMENT_MAX_CELL_UNITS", 1024):
                with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                    read_commitment(db, expected)
            with patch(module + "_COMMITMENT_MAX_ENCODED_BYTES", 2048):
                with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                    read_commitment(db, expected)
            self.assertEqual(db.execute("SELECT count(*) FROM b").fetchone(), (2,))
            db.execute("DELETE FROM b WHERE length(value)=4096")
            self.assertEqual(read_commitment(db, expected), baseline)

    def test_autoincrement_sequence_is_committed_evidence(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE holds(id INTEGER PRIMARY KEY AUTOINCREMENT, amount TEXT)")
            db.execute("INSERT INTO holds(amount) VALUES ('1.00')")
            expected = _catalog(db)
            before = read_commitment(db, expected)
            db.execute("UPDATE sqlite_sequence SET seq=2 WHERE name='holds'")
            self.assertEqual(db.execute("SELECT * FROM holds").fetchall(), [(1, "1.00")])
            self.assertNotEqual(read_commitment(db, expected), before)


class FinancialCapacityEnvelopeTests(unittest.TestCase):
    def test_exact_framing_and_independent_row_byte_limits(self):
        module = "alphora._financial_preflight."
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE a(value)")
            db.execute("CREATE TABLE b(value)")
            db.execute("INSERT INTO a VALUES (?)", ("é",))
            db.execute("INSERT INTO b VALUES (?)", (b"abc",))
            expected = _catalog(db)
            frames = [_FINANCIAL_COMMITMENT_VERSION,
                      _commitment_row(expected[0]), _commitment_row(expected[1]),
                      str(len(expected[2])).encode("ascii")]
            frames.extend(_commitment_row(entry) for entry in expected[2])
            for name, value in (("a", "é"), ("b", b"abc")):
                frames.extend((_commitment_row((name,)), b"1",
                               _commitment_row((value,))))
            exact_bytes = sum(8 + len(frame) for frame in frames)
            db.execute("BEGIN IMMEDIATE")
            try:
                digest = _financial_state_commitment_locked(db, expected)
                with patch(module + "_COMMITMENT_MAX_ROWS", 3), patch(
                        module + "_COMMITMENT_MAX_ENCODED_BYTES", exact_bytes + 20):
                    self.assertEqual(_require_financial_capacity_locked(
                        db, expected, additional_rows=1, additional_encoded_bytes=20),
                        (digest, 2, exact_bytes))
                    for rows, size in ((2, 20), (1, 21)):
                        with self.subTest(rows=rows, size=size), self.assertRaisesRegex(
                                ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                            _require_financial_capacity_locked(
                                db, expected, additional_rows=rows,
                                additional_encoded_bytes=size)
                self.assertEqual(_financial_state_commitment_locked(db, expected), digest)
            finally:
                db.execute("ROLLBACK")

    def test_envelope_is_not_negative_credit_or_implicit_boolean(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE a(value)")
            expected = _catalog(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                for rows, size in ((-1, 0), (0, -1), (True, 0), (0, False),
                                   (1.0, 0), (0, "1")):
                    with self.subTest(rows=rows, size=size), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_CAPACITY_ENVELOPE_INVALID"):
                        _require_financial_capacity_locked(
                            db, expected, additional_rows=rows,
                            additional_encoded_bytes=size)
            finally:
                db.execute("ROLLBACK")
            with self.assertRaisesRegex(ValueError, "FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED"):
                _require_financial_capacity_locked(
                    db, expected, additional_rows=0, additional_encoded_bytes=0)
