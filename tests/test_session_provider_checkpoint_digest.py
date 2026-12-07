"""Offline digest tests; no runtime admission or credentials."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_provider_checkpoint_digest import provider_checkpoint_digest


class ProviderCheckpointDigestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "provider.sqlite"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE provider (id INTEGER PRIMARY KEY, generation INTEGER,
                                   clock INTEGER, halted INTEGER);
            CREATE TABLE challenges (id TEXT PRIMARY KEY, receipt BLOB)
                WITHOUT ROWID;
            CREATE TABLE operations (id INTEGER PRIMARY KEY AUTOINCREMENT,
                                     payload TEXT);
            INSERT INTO provider VALUES (1, 1, 0, 0);
            INSERT INTO challenges VALUES ('a', X'01');
            INSERT INTO operations(payload) VALUES ('enrolled');
        """)
        # Synthetic provisioning only: pin once, not during later admission.
        self.schema = tuple(self.db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
            "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        self.db.execute("BEGIN IMMEDIATE")

    def digest(self):
        return provider_checkpoint_digest(self.db, expected_schema=self.schema)

    def test_every_state_table_and_version_bound_with_rollback(self):
        original = self.digest()
        for sql in (
            "UPDATE provider SET halted=1",
            "UPDATE provider SET clock=clock+1",
            "UPDATE provider SET generation=generation+1",
            "UPDATE challenges SET receipt=X'02'",
            "UPDATE operations SET payload='changed'",
            "UPDATE sqlite_sequence SET seq=seq+1",
            "PRAGMA user_version=2",
            "PRAGMA application_id=123",
        ):
            with self.subTest(sql=sql):
                self.db.execute(sql)
                self.assertNotEqual(self.digest(), original)
                self.db.rollback()
                self.db.execute("BEGIN IMMEDIATE")
                self.assertEqual(self.digest(), original)

    def test_exact_digest_reopen_and_typed_receipts(self):
        original = self.digest()
        self.db.execute("UPDATE challenges SET receipt='01'")
        self.assertNotEqual(self.digest(), original)
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE provider SET clock=7")
        committed = self.digest()
        self.db.commit()
        with sqlite3.connect(self.path, isolation_level=None) as other:
            other.execute("BEGIN IMMEDIATE")
            self.assertEqual(provider_checkpoint_digest(
                other, expected_schema=self.schema), committed)
            other.rollback()

    def test_reject_unknown_schema_attached_state_and_unsupported_money(self):
        self.db.execute("CREATE TABLE unexpected (value TEXT)")
        with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
            self.digest()
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE provider SET clock=0.5")
        with self.assertRaisesRegex(ValueError, "STORAGE_CLASS"):
            self.digest()
        self.db.rollback()
        self.db.execute("ATTACH DATABASE ':memory:' AS unexpected")
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(ValueError, "MAIN_ONLY"):
            self.digest()
        self.db.rollback()
        self.db.execute("DETACH DATABASE unexpected")
        with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
            self.digest()

    def test_rowid_and_schema_mutation_bound(self):
        original = self.digest()
        self.db.execute("UPDATE operations SET id=7")
        self.assertNotEqual(self.digest(), original)
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("CREATE TRIGGER unexpected AFTER UPDATE ON provider "
                        "BEGIN SELECT 1; END")
        with self.assertRaisesRegex(ValueError, "SCHEMA_MISMATCH"):
            self.digest()
