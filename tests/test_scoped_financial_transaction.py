"""SQL scope regressions for the opt-in trusted local owner only."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations


class ScopedFinancialTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        for name in ("book", "ledger", "unregistered"):
            self.db.execute("CREATE TABLE " + name + " (value INTEGER)")
            self.db.execute("INSERT INTO " + name + " VALUES (0)")
        self.snapshots = {name: (lambda name=name: tuple(self.db.execute(
            "SELECT * FROM " + name))) for name in ("book", "ledger")}
        self.tables = {"book": ("book",), "ledger": ("ledger",)}

    def owner(self):
        return _scoped_financial_write(self.db, self.snapshots, self.tables)

    def assert_unchanged(self):
        self.assertFalse(self.db.in_transaction)
        for name in ("book", "ledger", "unregistered"):
            self.assertEqual(self.db.execute("SELECT * FROM " + name).fetchone(), (0,))

    def test_component_writes_commit_together(self):
        with self.owner() as tx:
            tx.apply("book", self.db.execute, "UPDATE book SET value=1")
            tx.apply("ledger", self.db.execute, "UPDATE ledger SET value=2")
        self.assertEqual(self.snapshots["book"](), ((1,),))
        self.assertEqual(self.snapshots["ledger"](), ((2,),))

    def test_commit_and_rollback_callbacks_denied(self):
        for statement in ("COMMIT", "ROLLBACK", "SAVEPOINT x"):
            with self.subTest(statement=statement):
                def operation():
                    self.db.execute("UPDATE book SET value=1")
                    try:
                        self.db.execute(statement)
                    except sqlite3.DatabaseError:
                        pass
                with self.assertRaises(FinancialTransactionError):
                    with self.owner() as tx:
                        tx.apply("book", operation)
                self.assert_unchanged()

    def test_sibling_cached_and_net_zero_writes_denied(self):
        statement = "UPDATE ledger SET value=0"
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.apply("ledger", self.db.execute, statement)
                def operation():
                    try:
                        self.db.execute(statement)
                    except sqlite3.DatabaseError:
                        pass
                tx.apply("book", operation)
        self.assert_unchanged()

    def test_caught_direct_write_denial_poisons_owner(self):
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.apply("book", self.db.execute, "UPDATE book SET value=1")
                try:
                    self.db.execute("UPDATE unregistered SET value=0")
                except sqlite3.DatabaseError:
                    pass
        self.assert_unchanged()

    def test_snapshot_cannot_mutate(self):
        original = self.snapshots["book"]
        def snapshot():
            try:
                self.db.execute("UPDATE book SET value=0")
            except sqlite3.DatabaseError:
                pass
            return original()
        self.snapshots["book"] = snapshot
        with self.assertRaises(FinancialTransactionError):
            with self.owner():
                self.fail("snapshot denial must prevent entry")
        self.assert_unchanged()

    def test_real_book_ledger_schema_rejects_sibling_write(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "shared.db"
            book = OfflineReservations(path, session_id="2026-12-06")
            book.close()
            ledger = OrderLedger(path, session_id="2026-12-06")
            ledger.close()
            db = sqlite3.connect(path, isolation_level=None)
            try:
                snapshots = {
                    "book": lambda: tuple(db.execute("SELECT * FROM book_meta ORDER BY key")),
                    "ledger": lambda: tuple(db.execute("SELECT * FROM ledger_meta ORDER BY key")),
                }
                before = tuple(db.iterdump())
                with self.assertRaises(FinancialTransactionError):
                    with _scoped_financial_write(db, snapshots, {
                            "book": ("book_meta",), "ledger": ("ledger_meta",)}) as tx:
                        def operation():
                            db.execute("UPDATE book_meta SET value=value")
                            try:
                                db.execute("UPDATE ledger_meta SET value=value")
                            except sqlite3.DatabaseError:
                                pass
                        tx.apply("book", operation)
                self.assertEqual(tuple(db.iterdump()), before)
                self.assertFalse(db.in_transaction)
            finally:
                db.close()

    def test_implicit_rollback_denies_cached_and_fresh_dml_after_restart(self):
        # A constraint rollback can bypass the SQL transaction authorizer.
        # Test all three component scopes, both journal modes and both
        # statement-level and schema-level rollback conflict policies.
        for journal in ("DELETE", "WAL"):
            for schema_rollback in (False, True):
                for component in ("book", "ledger", "venue"):
                    with self.subTest(journal=journal, schema=schema_rollback,
                                      component=component):
                        self._assert_implicit_rollback(journal, schema_rollback,
                                                       component)

    def _assert_implicit_rollback(self, journal, schema_rollback, component):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "rollback.db"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                self.assertEqual(db.execute(
                    "PRAGMA journal_mode=" + journal).fetchone()[0], journal.lower())
                names = ("book", "ledger", "venue")
                for name in names:
                    constraint = " UNIQUE ON CONFLICT ROLLBACK" if schema_rollback else " UNIQUE"
                    db.execute("CREATE TABLE " + name +
                               " (identity INTEGER" + constraint + ", value INTEGER)")
                    db.execute("INSERT INTO " + name + " VALUES(0,0)")
                before = tuple(db.iterdump())
                snapshots = {name: (lambda name=name: tuple(db.execute(
                    "SELECT * FROM " + name))) for name in names}
                tables = {name: (name,) for name in names}
                cached = "UPDATE " + component + " SET value=? WHERE identity=0"
                fresh = "UPDATE " + component + " SET value=99"
                conflict = ("INSERT INTO " if schema_rollback else
                            "INSERT OR ROLLBACK INTO ") + component + " VALUES(0,0)"

                def operation():
                    db.execute(cached, (1,))
                    self.assertTrue(db.in_transaction)
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.execute(conflict)
                    self.assertFalse(db.in_transaction)
                    # Cached statement first: prepare-time checks alone are
                    # insufficient here. Both attempts must fail closed.
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.execute(cached, (9,))
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.execute(fresh)

                with self.assertRaises(FinancialTransactionError):
                    with _scoped_financial_write(db, snapshots, tables) as tx:
                        tx.apply(component, operation)
                self.assertFalse(db.in_transaction)
                self.assertEqual(tuple(db.iterdump()), before)
                # The fence belongs only to the owner; connection can be
                # reused for a new clean transaction after failure.
                with _scoped_financial_write(db, snapshots, tables) as tx:
                    tx.apply(component, db.execute, cached, (0,))
                self.assertEqual(tuple(db.iterdump()), before)
            finally:
                db.close()
            reopened = sqlite3.connect(path)
            try:
                self.assertEqual(tuple(reopened.iterdump()), before)
            finally:
                reopened.close()
