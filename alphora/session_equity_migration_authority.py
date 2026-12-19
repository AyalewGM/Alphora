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
from pathlib import Path
import sqlite3
import stat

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


class OwnedOfflineConfirmationJournal:
    """Bind both callbacks to one pre-enrolled local journal.

    Each operation owns a fresh zero-wait connection, not passed to external
    callbacks. No create, reset or enrollment API is exposed. The caller must
    independently authenticate enrollment, retain the device/inode pin across
    restarts and protect the restore domain. Never obtain the pin by observing
    the candidate file at recovery time. Device/inode pins alone cannot detect
    in-place restore or inode reuse, and are not authentication.
    Pathname checks are negative controls, not descriptor authentication,
    continuous namespace integrity or protection from malicious Python code.

    The independent callbacks must bind the exact plan to one authenticated,
    durable, monotonic one-shot claim outside the local restore domain.
    Consume must be an atomic unused-to-consumed CAS, never an idempotent
    success for a consumed claim. Verify must be read-only. A crash between
    external and local commits strands the attempt: neither may be reset.
    These callbacks are a contract, not an implemented trusted service.
    """
    def __init__(self, path, *, pinned_plan, pinned_file_identity,
                 verify_journal_enrollment, consume_independent_attempt,
                 verify_independent_attempt):
        if (type(pinned_plan) is not GuardedMigrationPlan
                or not callable(verify_journal_enrollment)
                or not callable(consume_independent_attempt)
                or not callable(verify_independent_attempt)):
            raise ValueError("MIGRATION_ATTEMPT_PIN")
        pinned_plan.fields()
        self._plan = pinned_plan
        self._verify_enrollment = verify_journal_enrollment
        self._consume_independent = consume_independent_attempt
        self._verify_independent = verify_independent_attempt
        self._path = Path(path).resolve(strict=True)
        # Never learn the enrollment identity from the file being opened.
        # The trusted caller must retain this pin outside the restore domain.
        if (type(pinned_file_identity) is not tuple
                or len(pinned_file_identity) != 2
                or any(type(value) is not int or value < 0
                       for value in pinned_file_identity)
                or pinned_file_identity[1] == 0):
            raise ValueError("MIGRATION_ATTEMPT_FILE_IDENTITY")
        self._identity = pinned_file_identity
        self._enrolled()

    def _file_identity(self):
        try:
            info = self._path.stat(follow_symlinks=False)
        except OSError as exc:
            raise ValueError("MIGRATION_ATTEMPT_FILE_IDENTITY") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("MIGRATION_ATTEMPT_FILE_IDENTITY")
        return info.st_dev, info.st_ino

    def _enrolled(self):
        if (self._file_identity() != self._identity
                or self._verify_enrollment(self._plan, self._path) is not True
                or self._file_identity() != self._identity):
            raise ValueError("MIGRATION_ATTEMPT_FILE_IDENTITY")

    @contextmanager
    def _journal(self, plan):
        if type(plan) is not GuardedMigrationPlan or plan != self._plan:
            raise ValueError("MIGRATION_ATTEMPT_PIN")
        self._enrolled()
        db = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True,
                             isolation_level=None, timeout=0)
        try:
            db.execute("PRAGMA synchronous=FULL")
            self._enrolled()
            yield OfflineConfirmationAttemptJournal(db)
            self._enrolled()
        finally:
            try:
                if db.in_transaction:
                    db.rollback()
            finally:
                db.close()

    def _independent_consumed(self, plan):
        if self._verify_independent(plan) is not True:
            raise ValueError("MIGRATION_ATTEMPT_INDEPENDENT_PIN")

    def consume(self, plan):
        with self._journal(plan) as journal:
            # Consume outside the local restore domain first. Any ambiguity
            # strands the claim; never automatically retry or undo it.
            if self._consume_independent(plan) is not True:
                raise ValueError("MIGRATION_ATTEMPT_INDEPENDENT_CONSUME")
            self._independent_consumed(plan)
            self._enrolled()
            result = journal.consume(plan)
            self._independent_consumed(plan)
            return result

    @contextmanager
    def hold_consumed(self, plan):
        with self._journal(plan) as journal:
            with journal.hold_consumed(plan) as held:
                self._independent_consumed(plan)
                self._enrolled()
                yield held
                self._independent_consumed(plan)
                self._enrolled()
