"""Standalone connection-policy tests; no runtime wiring or settlement."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from alphora._financial_connection_policy import (
    FinancialConnectionPolicyError, verify_financial_connection,
)


class FinancialConnectionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = sqlite3.connect(Path(self.root.name) / "financial.db", isolation_level=None)
        self.addCleanup(self.db.close)
        for statement in ("foreign_keys=ON", "recursive_triggers=ON",
                          "ignore_check_constraints=OFF", "synchronous=FULL"):
            self.db.execute("PRAGMA " + statement)
        self.db.execute("CREATE TABLE history (value INTEGER CHECK(value > 0))")
        self.db.execute("INSERT INTO history VALUES (1)")

    def test_delete_and_wal_verified_without_mutation(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal):
                self.db.execute("PRAGMA journal_mode=" + journal)
                before = tuple(self.db.iterdump())
                verify_financial_connection(self.db)
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(tuple(self.db.iterdump()), before)

    def test_unsafe_settings_rejected_without_repair(self):
        for name, bad, good in (("foreign_keys", 0, 1),
                                ("recursive_triggers", 0, 1),
                                ("ignore_check_constraints", 1, 0),
                                ("synchronous", 1, 2),
                                ("journal_mode", "memory", "delete")):
            with self.subTest(name=name):
                self.db.execute(f"PRAGMA {name}={bad}")
                with self.assertRaisesRegex(FinancialConnectionPolicyError, "UNSAFE"):
                    verify_financial_connection(self.db)
                self.assertEqual(self.db.execute("PRAGMA " + name).fetchone()[0], bad)
                self.db.execute(f"PRAGMA {name}={good}")
                verify_financial_connection(self.db)

    def test_writable_schema_rejected_in_both_journal_modes(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal):
                self.db.execute("PRAGMA journal_mode=" + journal)
                before = tuple(self.db.iterdump())
                self.db.execute("PRAGMA writable_schema=ON")
                try:
                    with self.assertRaisesRegex(FinancialConnectionPolicyError,
                                                "UNSAFE:writable_schema"):
                        verify_financial_connection(self.db)
                    self.assertEqual(self.db.execute("PRAGMA writable_schema").fetchone(), (1,))
                    self.assertFalse(self.db.in_transaction)
                    self.assertEqual(tuple(self.db.iterdump()), before)
                finally:
                    self.db.execute("PRAGMA writable_schema=OFF")
                verify_financial_connection(self.db)

    def test_existing_transaction_untouched(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(FinancialConnectionPolicyError, "ALREADY_IN_TRANSACTION"):
                verify_financial_connection(self.db)
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.execute("ROLLBACK")

    def test_attached_database_and_memory_rejected(self):
        self.db.execute("ATTACH DATABASE ':memory:' AS extra")
        with self.assertRaisesRegex(FinancialConnectionPolicyError, "NOT_EXCLUSIVE_FILE"):
            verify_financial_connection(self.db)
        self.db.execute("DETACH DATABASE extra")
        with sqlite3.connect(":memory:") as db:
            with self.assertRaisesRegex(FinancialConnectionPolicyError, "NOT_EXCLUSIVE_FILE"):
                verify_financial_connection(db)

    def test_denied_readback_fails_closed(self):
        self.db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY
                               if action == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK)
        try:
            with self.assertRaisesRegex(FinancialConnectionPolicyError, "UNVERIFIABLE"):
                verify_financial_connection(self.db)
        finally:
            self.db.set_authorizer(None)
