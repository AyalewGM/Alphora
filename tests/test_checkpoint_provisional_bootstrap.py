"""Synthetic provisional checkpoint provisioning; no operational enrollment."""
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_equity import SessionEquityCheckpoint

SESSION = "2026-11-02"
RECEIPT = "a" * 64


class _FaultConnection(sqlite3.Connection):
    fault = None
    substitute = False

    def execute(self, sql, parameters=()):
        if self.substitute and sql.startswith("INSERT INTO session_equity_"):
            if "genesis" in sql:
                parameters = (*parameters[:-1], "b" * 64)
            elif "checkpoint" in sql:
                parameters = (*parameters[:3], "b" * 64, *parameters[4:])
        result = super().execute(sql, parameters)
        if self.fault and sql.startswith(self.fault):
            raise RuntimeError("injected provisioning acknowledgement failure")
        return result


class CheckpointProvisionalBootstrapTests(unittest.TestCase):
    def _provision(self, db):
        return SessionEquityCheckpoint(db)._bootstrap_in_transaction(
            SESSION, D("100000"), RECEIPT, proven_new_book=True)

    def test_requires_owner_and_does_not_control_transaction(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "checkpoint.db"
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    db.execute("PRAGMA journal_mode=" + mode)
                    with self.assertRaisesRegex(ValueError, "SESSION_OWNER_TRANSACTION_REQUIRED"):
                        self._provision(db)
                    db.execute("CREATE TABLE owner_evidence (value TEXT)")
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("INSERT INTO owner_evidence VALUES ('provisional')")
                    trace = []
                    db.set_trace_callback(trace.append)
                    expected = self._provision(db)
                    db.set_trace_callback(None)
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(expected.opening_receipt, RECEIPT)
                    self.assertEqual(expected.revision, 0)
                    self.assertFalse(expected.halted)
                    self.assertFalse(any(sql.split()[0].upper() in
                                         ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")
                                         for sql in trace))
                    db.execute("ROLLBACK")
                    self.assertEqual(db.execute("SELECT * FROM owner_evidence").fetchall(), [])
                    self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'session_equity_%'").fetchall(), [])
                    db.execute("BEGIN IMMEDIATE")
                    expected = self._provision(db)
                    db.execute("COMMIT")
                finally:
                    db.close()
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    self.assertEqual(SessionEquityCheckpoint(db).snapshot(), expected)
                    with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_EXISTS"):
                        SessionEquityCheckpoint(db).bootstrap(
                            SESSION, D("100000"), RECEIPT, proven_new_book=True)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                finally:
                    db.close()

    def test_owner_rolls_back_partial_provisioning(self):
        for mode in ("DELETE", "WAL"):
            for prefix in ("CREATE TABLE session_equity_checkpoint",
                           "INSERT INTO session_equity_genesis",
                           "INSERT INTO session_equity_checkpoint"):
                with self.subTest(mode=mode, prefix=prefix), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "checkpoint.db"
                    db = sqlite3.connect(path, isolation_level=None, factory=_FaultConnection)
                    try:
                        db.execute("PRAGMA journal_mode=" + mode)
                        db.execute("CREATE TABLE owner_evidence (value TEXT)")
                        db.execute("INSERT INTO owner_evidence VALUES ('committed')")
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("INSERT INTO owner_evidence VALUES ('provisional')")
                        db.fault = prefix
                        with self.assertRaisesRegex(RuntimeError, "injected provisioning"):
                            self._provision(db)
                        self.assertTrue(db.in_transaction)
                        db.execute("ROLLBACK")
                    finally:
                        db.close()
                    db = sqlite3.connect(path, isolation_level=None)
                    try:
                        self.assertEqual(db.execute("SELECT * FROM owner_evidence").fetchall(), [("committed",)])
                        self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'session_equity_%'").fetchall(), [])
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    finally:
                        db.close()

    def test_standalone_rejects_coherent_but_wrong_opening_receipt(self):
        db = sqlite3.connect(":memory:", isolation_level=None, factory=_FaultConnection)
        try:
            db.substitute = True
            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_WRITE_MISMATCH"):
                SessionEquityCheckpoint(db).bootstrap(
                    SESSION, D("100000"), RECEIPT, proven_new_book=True)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'session_equity_%'").fetchall(), [])
        finally:
            db.close()
