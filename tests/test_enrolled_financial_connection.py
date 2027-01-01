import sqlite3
import tempfile
import unittest
from pathlib import Path

from alphora._financial_connection_policy import (
    FinancialConnectionPolicyError, _open_enrolled_financial_connection,
)


class EnrolledFinancialConnectionTests(unittest.TestCase):
    def test_owned_connection_current_wal_and_delete_no_auto_commit(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial?immutable=1.db"
                writer = sqlite3.connect(path, isolation_level=None)
                try:
                    writer.execute("PRAGMA journal_mode=" + journal)
                    if journal == "WAL":
                        writer.execute("PRAGMA wal_autocheckpoint=0")
                    writer.execute("CREATE TABLE evidence (value INTEGER)")
                    writer.execute("INSERT INTO evidence VALUES (1)")
                    if journal == "WAL":
                        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    writer.execute("UPDATE evidence SET value=2")
                    info = path.stat()
                    with _open_enrolled_financial_connection(
                            str(path), device=info.st_dev, inode=info.st_ino) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        self.assertEqual(db.execute("SELECT value FROM evidence").fetchone(), (2,))
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("UPDATE evidence SET value=3")
                    self.assertEqual(writer.execute("SELECT value FROM evidence").fetchone(), (2,))
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute("SELECT 1")
                finally:
                    writer.close()

    def test_missing_wrong_identity_alias_and_uri_never_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "financial.db"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE evidence (value INTEGER)")
            db.commit()
            db.close()
            info = path.stat()
            alias = Path(tmp) / "alias.db"
            alias.symlink_to(path)
            missing = Path(tmp) / "missing.db"
            for candidate, device, inode in (
                    (str(path), info.st_dev, info.st_ino + 1),
                    (str(alias), info.st_dev, info.st_ino),
                    (str(missing), info.st_dev, info.st_ino),
                    (path.as_uri() + "?immutable=1", info.st_dev, info.st_ino),
                    (str(path), True, info.st_ino)):
                with self.subTest(candidate=candidate, inode=inode):
                    with self.assertRaises(FinancialConnectionPolicyError):
                        with _open_enrolled_financial_connection(
                                candidate, device=device, inode=inode):
                            self.fail("unverified connection yielded")
            self.assertFalse(missing.exists())
