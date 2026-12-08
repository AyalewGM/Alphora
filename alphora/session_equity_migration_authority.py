"""Offline durable CAS reference for a single pinned migration (#42).

This is not an independently authenticated authority, a transport, or an
admission gate. Its file must be independently enrolled and isolated from
the financial database and its restore domain by the future composition root.
All reference connections must use timeout=0; this bounds local SQLite lock
waiting, not arbitrary transport latency or filesystem I/O. The expected phase
must be retained outside this store; never refresh it from
the store after an ambiguous write. No proof signing or automatic retry.
"""
from contextlib import contextmanager
import sqlite3

from .session_authority_contract import _canonical
from .session_equity_migration_proof import GuardedMigrationPlan


class OfflineMigrationAuthority:
    """One immutable plan, READY -> PENDING -> CONFIRMED, no reset."""
    _SCHEMA = ("CREATE TABLE migration_authority ("
               "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
               "payload BLOB NOT NULL)")
    _NEXT = {"READY": "PENDING", "PENDING": "CONFIRMED"}

    def __init__(self, db):
        if not isinstance(db, sqlite3.Connection):
            raise ValueError("MIGRATION_AUTHORITY_DATABASE")
        self._db = db

    @staticmethod
    def _payload(plan, phase):
        if (type(plan) is not GuardedMigrationPlan or type(phase) is not str
                or phase not in ("READY", "PENDING", "CONFIRMED")):
            raise ValueError("MIGRATION_AUTHORITY_PIN")
        return _canonical(["alphora.offline-migration-authority.v1",
                           phase, plan.fields(),
                           plan.revision + int(phase == "CONFIRMED")])

    @contextmanager
    def _locked(self):
        db = self._db
        if db.in_transaction or getattr(db, "autocommit", None) is False:
            raise ValueError("MIGRATION_AUTHORITY_TRANSACTION")
        # Never wait on another local SQLite writer while a financial
        # reservation may be held by the caller. Reject rather than mutate
        # the connection's configured busy handler; a consumed attempt
        # remains consumed if acquiring the next reservation fails.
        if db.execute("PRAGMA busy_timeout").fetchone() != (0,):
            raise ValueError("MIGRATION_AUTHORITY_BUSY_TIMEOUT")
        db.execute("BEGIN IMMEDIATE")
        try:
            databases = db.execute("PRAGMA database_list").fetchall()
            if (not any(n == "main" and p for _, n, p in databases)
                    or any(n not in ("main", "temp") for _, n, _ in databases)
                    or db.execute("SELECT 1 FROM temp.sqlite_schema").fetchone()
                    is not None):
                raise ValueError("MIGRATION_AUTHORITY_TOPOLOGY")
            if (db.execute("PRAGMA main.journal_mode").fetchone()
                    not in (("delete",), ("truncate",), ("persist",), ("wal",))
                    or db.execute("PRAGMA main.synchronous").fetchone()
                    not in ((2,), (3,))):
                raise ValueError("MIGRATION_AUTHORITY_DURABILITY")
            yield
            if db.execute("PRAGMA busy_timeout").fetchone() != (0,):
                raise ValueError("MIGRATION_AUTHORITY_BUSY_TIMEOUT")
            db.execute("COMMIT")
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")

    def _schema(self):
        return self._db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema"
        ).fetchall()

    def _rows(self):
        if self._schema() != [
                ("table", "migration_authority", "migration_authority", self._SCHEMA)]:
            raise ValueError("MIGRATION_AUTHORITY_SCHEMA")
        return self._db.execute(
            "SELECT singleton,payload FROM main.migration_authority").fetchall()

    def enroll(self, plan):
        """Explicit first enrollment in a separate, empty offline store."""
        payload = self._payload(plan, "READY")
        with self._locked():
            if self._schema():
                raise ValueError("MIGRATION_AUTHORITY_ALREADY_ENROLLED")
            self._db.execute(self._SCHEMA)
            self._db.execute(
                "INSERT INTO main.migration_authority VALUES(1,?)", (payload,))
            if self._rows() != [(1, payload)]:
                raise ValueError("MIGRATION_AUTHORITY_WRITE")

    def verify(self, plan, *, expected_phase):
        """Compare against an externally retained pin; never discover latest."""
        expected = self._payload(plan, expected_phase)
        with self._locked():
            if self._rows() != [(1, expected)]:
                raise ValueError("MIGRATION_AUTHORITY_MISMATCH")

    def advance(self, plan, *, expected_phase):
        """Exact one-way CAS; successful return occurs only after commit."""
        before = self._payload(plan, expected_phase)
        if expected_phase not in self._NEXT:
            raise ValueError("MIGRATION_AUTHORITY_TERMINAL")
        after = self._payload(plan, self._NEXT[expected_phase])
        with self._locked():
            if self._rows() != [(1, before)]:
                raise ValueError("MIGRATION_AUTHORITY_MISMATCH")
            updated = self._db.execute(
                "UPDATE main.migration_authority SET payload=? "
                "WHERE singleton=1 AND payload=?", (after, before))
            if updated.rowcount != 1 or self._rows() != [(1, after)]:
                raise ValueError("MIGRATION_AUTHORITY_WRITE")


class OfflineConfirmationAttemptJournal:
    """One-shot offline attempt pin, enrolled in a separate local store.

    This is a reference implementation for the trusted caller's durable
    attempt-consumption contract, not an authenticated independent service.
    The caller must protect this file from replacement and joint rollback
    with either the financial database or migration authority. A consumed
    attempt has no reset or automatic retry, including after process death.
    """
    _SCHEMA = ("CREATE TABLE confirmation_attempt ("
               "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
               "payload BLOB NOT NULL)")

    def __init__(self, db):
        self._store = OfflineMigrationAuthority(db)
        self._db = db

    @staticmethod
    def _payload(plan, consumed):
        if type(plan) is not GuardedMigrationPlan:
            raise ValueError("MIGRATION_ATTEMPT_PIN")
        return _canonical(["alphora.offline-confirmation-attempt.v1",
                           plan.fields(), consumed])

    def _rows(self):
        if self._store._schema() != [
                ("table", "confirmation_attempt", "confirmation_attempt", self._SCHEMA)]:
            raise ValueError("MIGRATION_ATTEMPT_SCHEMA")
        return self._db.execute(
            "SELECT singleton,payload FROM main.confirmation_attempt").fetchall()

    def enroll(self, plan):
        """Explicit enrollment before any confirmation request."""
        payload = self._payload(plan, False)
        with self._store._locked():
            if self._store._schema():
                raise ValueError("MIGRATION_ATTEMPT_ALREADY_ENROLLED")
            self._db.execute(self._SCHEMA)
            self._db.execute(
                "INSERT INTO main.confirmation_attempt VALUES(1,?)", (payload,))
            if self._rows() != [(1, payload)]:
                raise ValueError("MIGRATION_ATTEMPT_WRITE")

    def verify_consumed(self, plan):
        """Read the exact consumed pin; never mutate, enroll or reset it."""
        expected = self._payload(plan, True)
        with self._store._locked():
            if self._rows() != [(1, expected)]:
                raise ValueError("MIGRATION_ATTEMPT_CONSUMED_PIN_MISMATCH")
        return True

    @contextmanager
    def hold_consumed(self, plan):
        """Hold the same local journal writer reservation through verification.

        The claim must already be durable. Exclude other SQLite writers until
        the caller finishes; never reset or enroll on recovery. This does
        not authenticate the file or prevent filesystem/restore substitution.
        """
        expected = self._payload(plan, True)
        with self._store._locked():
            if self._rows() != [(1, expected)]:
                raise ValueError("MIGRATION_ATTEMPT_CONSUMED_PIN_MISMATCH")
            yield True
            if self._rows() != [(1, expected)]:
                raise ValueError("MIGRATION_ATTEMPT_CONSUMED_PIN_MISMATCH")

    def consume(self, plan):
        """Commit the exact one-way attempt claim before returning True."""
        before = self._payload(plan, False)
        after = self._payload(plan, True)
        with self._store._locked():
            if self._rows() != [(1, before)]:
                raise ValueError("MIGRATION_ATTEMPT_ALREADY_CONSUMED_OR_MISMATCH")
            updated = self._db.execute(
                "UPDATE main.confirmation_attempt SET payload=? "
                "WHERE singleton=1 AND payload=?", (after, before))
            if updated.rowcount != 1 or self._rows() != [(1, after)]:
                raise ValueError("MIGRATION_ATTEMPT_WRITE")
        return True
