"""Restricted offline SQLite provider transaction adapter for P0 #42.

A trusted composition root supplies an existing file and independently pinned
schema. Each transaction owns a fresh connection; callers receive a restricted
SQL capability, never a raw connection or cursor. This is not a Python sandbox,
an independent proof authority, or the common operational financial owner.
Other processes must still be excluded by the deployment/composition root.
"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .session_provider_checkpoint_digest import (
    _require_connection_policy, provider_checkpoint_digest,
)


class _ProviderTransaction:
    def __init__(self, db, schema):
        self._db = db
        self._schema = schema
        self._tables = frozenset(row[1] for row in schema if row[0] == "table"
                                 and not row[1].startswith("sqlite_"))
        self._active = True
        self._failed = False
        self._internal = False
        db.set_authorizer(self._authorize)

    def _authorize(self, action, first, second, database, source):
        # Only fixed, trusted internal observations may run PRAGMAs. No
        # caller-supplied SQL is evaluated while the internal flag is set.
        if self._internal:
            return sqlite3.SQLITE_OK
        if (action == sqlite3.SQLITE_SELECT and source is None
                or action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT,
                              sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
                and database == "main" and first in self._tables
                and source is None):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def _require_active(self):
        if not self._active or self._failed or not self._db.in_transaction:
            raise ValueError("PROVIDER_TRANSACTION_UNAVAILABLE")

    def execute(self, sql, parameters=()):
        """Restricted DML/SELECT; return detached rows, never a cursor.

        A failed statement poisons this transaction even if the caller catches
        the error. In particular an implicit ROLLBACK must not admit autocommit.
        """
        self._require_active()
        try:
            # Prevent caller objects from executing arbitrary Python adapters
            # during SQL execution. Supported provider values are exact types.
            if (type(sql) is not str or type(parameters) is not tuple
                    or any(type(v) not in (type(None), int, str, bytes)
                           for v in parameters)):
                raise ValueError("PROVIDER_TRANSACTION_PARAMETERS")
            cursor = self._db.execute(sql, parameters)
            try:
                rows = tuple(cursor.fetchall())
            finally:
                cursor.close()
            self._require_active()
            return rows
        except BaseException:
            self._failed = True
            raise

    def checkpoint_digest(self):
        self._require_active()
        self._internal = True
        try:
            _require_connection_policy(self._db)
            if (self._db.execute("PRAGMA main.integrity_check").fetchall()
                    != [("ok",)]
                    or self._db.execute("PRAGMA main.foreign_key_check")
                    .fetchone() is not None):
                raise ValueError("PROVIDER_TRANSACTION_INTEGRITY")
            digest = provider_checkpoint_digest(
                self._db, expected_schema=self._schema)
            self._require_active()
            return digest
        except BaseException:
            self._failed = True
            raise
        finally:
            self._internal = False


class SQLiteCheckpointProviderStore:
    """Opt-in store for CheckpointGuardedProviderStore, not runtime wiring."""

    def __init__(self, path, *, expected_schema):
        if type(expected_schema) is not tuple or not expected_schema:
            raise ValueError("PROVIDER_TRANSACTION_SCHEMA_REQUIRED")
        self._path = Path(path).absolute()
        self._schema = expected_schema

    @contextmanager
    def transaction(self):
        # mode=rw cannot accidentally enroll a missing database. Disabling
        # statement caching ensures authorization applies to every execution.
        db = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True,
                             isolation_level=None, cached_statements=0)
        tx = None
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if (db.execute("PRAGMA main.journal_mode").fetchone()
                    not in (("delete",), ("truncate",), ("persist",), ("wal",))
                    or db.execute("PRAGMA main.synchronous").fetchone()
                    != (2,)):
                raise ValueError("PROVIDER_TRANSACTION_DURABILITY")
            tx = _ProviderTransaction(db, self._schema)
            tx.checkpoint_digest()
            yield tx
            tx.checkpoint_digest()
            tx._active = False
            db.set_authorizer(None)
            db.commit()
            if db.in_transaction:
                raise ValueError("PROVIDER_TRANSACTION_UNCOMMITTED")
        except BaseException:
            if tx is not None:
                tx._active = False
            db.set_authorizer(None)
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            if tx is not None:
                tx._active = False
            db.close()
