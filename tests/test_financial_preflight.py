"""Preflight actual initialized financial components, no order admission."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _preflight_existing_financial_store
from alphora.broker._local_venue_config import _LocalVenueConfig

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D("100000"), D(0), D(1))


class FinancialPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def create(self, name):
        path = self.directory / name
        _create_financial_store(path, session_id=SESSION, venue_config=CONFIG)
        return path

    def check(self, path, **kwargs):
        return _preflight_existing_financial_store(
            path, session_id=kwargs.get("session_id", SESSION),
            venue_config=kwargs.get("venue_config", CONFIG))

    def dump(self, path):
        with closing(sqlite3.connect(path)) as db:
            return tuple(db.iterdump())

    def mutate(self, path, sql):
        with closing(sqlite3.connect(path)) as db:
            db.execute(sql)
            db.commit()

    def test_complete_store_and_existing_halt_not_modified(self):
        path = self.create("good.db")
        self.mutate(path, "UPDATE book_meta SET value='1' WHERE key='halted'")
        self.mutate(path, "UPDATE reconciliation_guard SET state='FATAL'")
        before = self.dump(path)
        self.assertIsNone(self.check(path))
        self.assertEqual(self.dump(path), before)

    def test_missing_or_extra_schema_is_rejected_without_repair(self):
        for i, sql in enumerate((
            "DROP TABLE order_fills",
            "DROP TABLE local_venue_config_v1",
            "CREATE TABLE extra(value TEXT)",
            "CREATE INDEX extra_index ON book_meta(value)",
            "CREATE VIEW extra_view AS SELECT * FROM book_meta",
            "CREATE TRIGGER extra_trigger AFTER UPDATE ON book_meta BEGIN SELECT 1; END",
            "PRAGMA user_version=0",
        )):
            with self.subTest(sql=sql):
                path = self.create(f"schema-{i}.db")
                self.mutate(path, sql)
                before = self.dump(path)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                    self.check(path)
                self.assertEqual(self.dump(path), before)

    def test_missing_file_and_partial_store_never_recreated(self):
        path = self.directory / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            self.check(path)
        self.assertFalse(path.exists())
        path.touch()
        with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
            self.check(path)
        self.assertEqual(path.stat().st_size, 0)

    def test_identity_and_corrupt_cash_rejected_without_repair(self):
        path = self.create("identity.db")
        before = self.dump(path)
        with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_BOOK_IDENTITY_MISMATCH"):
            self.check(path, session_id="2026-12-17")
        with self.assertRaisesRegex(ValueError, "LOCAL_VENUE_CONFIG_UNVERIFIED"):
            self.check(path, venue_config=_LocalVenueConfig("other", D("100000"), D(0), D(1)))
        self.assertEqual(self.dump(path), before)
        self.mutate(path, "UPDATE book_meta SET value='99999' WHERE key='cash'")
        before = self.dump(path)
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.check(path)
        self.assertEqual(self.dump(path), before)
