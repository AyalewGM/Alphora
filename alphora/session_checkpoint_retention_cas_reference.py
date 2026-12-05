"""Offline SQLite CAS reference for checkpoint retention (#42).

This is NOT an independent witness, an authentication mechanism, an
admission gate, or an OMS integration. A separately administered service
must pin identity, authenticate admission/floor, prevent database rollback,
and fence every writer. No runtime callers. Explicit reference provisioning
is separate from opening; absence is never evidence of abort.
"""
from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3

from .session_checkpoint_retention_transition import (
    RetentionEnrollment, RetentionState, bound_reservation,
    validate_retention_transition,
)
from .session_checkpoint_terminal_outcome import TerminalOutcome
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_authority_contract import _canonical


_NAMESPACE_SQL = "CREATE TABLE namespace(singleton INTEGER PRIMARY KEY CHECK(singleton=1), pin BLOB NOT NULL)"
_RETAINED_SQL = """CREATE TABLE retained(
                revision INTEGER PRIMARY KEY, ticket TEXT NOT NULL UNIQUE,
                attempt TEXT NOT NULL UNIQUE, enrollment BLOB NOT NULL,
                state BLOB NOT NULL)"""
_EXPECTED_SCHEMA = sorted((
    ("table", "namespace", "namespace", _NAMESPACE_SQL),
    ("table", "retained", "retained", _RETAINED_SQL),
    ("index", "sqlite_autoindex_retained_1", "retained", None),
    ("index", "sqlite_autoindex_retained_2", "retained", None),
))


def _stored_state(state):
    """Versioned local envelope, not authenticated or rollback-resistant."""
    return _canonical(["alphora.reference-retention-row.v2", state.phase,
                       state.successor,
                       None if state.terminal is None else state.terminal.outcome,
                       state.canonical().hex()])


def _validated_state(raw, enrollment):
    # The canonical transcript is a digest, not a reversible successor.
    # Reconstruct from explicit fields and the expected enrollment.
    # Never accept opaque bytes or implicitly migrate the previous encoding.
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("RETENTION_STORED_STATE")
    try:
        version, phase, successor, outcome, _ = json.loads(raw)
        if version != "alphora.reference-retention-row.v2":
            raise ValueError("RETENTION_ROW_VERSION")
        if outcome is None:
            terminal = None
        elif outcome == "ABORTED":
            terminal = TerminalOutcome(outcome, enrollment.claim.expected_digest)
        elif outcome == "COMMITTED":
            terminal = TerminalOutcome(outcome, successor)
        else:
            raise ValueError("RETENTION_ROW_OUTCOME")
        state = RetentionState(enrollment, phase, successor, terminal)
        if _stored_state(state) != raw:
            raise ValueError("RETENTION_ROW_NONCANONICAL")
        return state
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ValueError("RETENTION_STORED_STATE") from exc


class ReferenceRetentionCAS:
    def __init__(self, path, *, pinned_identity):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("RETENTION_IDENTITY")
        self._pin = _canonical(pinned_identity.fields())
        self._identity = pinned_identity
        self._uri = Path(path).resolve().as_uri() + "?mode=rw"
        # Missing stores or schema must fail; opening never initializes.
        with self._transaction() as db:
            row = db.execute("SELECT pin FROM namespace WHERE singleton=1").fetchone()
            if row != (self._pin,):
                raise ValueError("RETENTION_NAMESPACE")
            db.execute("SELECT revision, ticket, attempt, enrollment, state FROM retained LIMIT 0")

    @classmethod
    def provision_reference(cls, path, *, pinned_identity):
        """Explicit synthetic setup only; never call during recovery."""
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("RETENTION_IDENTITY")
        pin = _canonical(pinned_identity.fields())
        path = Path(path)
        # Exclusive creation prevents silent replacement of an existing file.
        with path.open("xb"):
            pass
        db = sqlite3.connect(str(path), isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(_NAMESPACE_SQL)
            db.execute("INSERT INTO namespace VALUES(1, ?)", (pin,))
            db.execute(_RETAINED_SQL)
            db.commit()
        finally:
            db.close()
        return cls(path, pinned_identity=pinned_identity)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self._uri, uri=True, isolation_level=None, timeout=5)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            self._verify_schema(db)
            self._verify_namespace(db)
            yield db
            self._verify_schema(db)
            self._verify_namespace(db)
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _key(self, enrollment):
        if type(enrollment) is not RetentionEnrollment:
            raise ValueError("RETENTION_ENROLLMENT")
        if enrollment.identity != self._identity:
            raise ValueError("RETENTION_NAMESPACE")
        return (enrollment.claim.revision, enrollment.claim.ticket,
                enrollment.attempt, enrollment.key())

    @staticmethod
    def _verify_schema(db):
        # Exact schema of this version, including unique indexes. Reject
        # unexpected triggers, views and DDL; never auto-migrate a reference.
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        ).fetchall()
        if rows != _EXPECTED_SCHEMA:
            raise ValueError("RETENTION_SCHEMA")

    def _verify_namespace(self, db):
        if db.execute("SELECT singleton,pin FROM namespace").fetchall() != [(1, self._pin)]:
            raise ValueError("RETENTION_NAMESPACE")

    def reserve_reference(self, enrollment):
        """Only for a separately admitted reference attempt, not recovery.

        One slot per revision in the pinned namespace, even with a fresh
        ticket or attempt ID. No second slot after abort at the same revision:
        conservative containment until authority reconciliation is specified.
        """
        key = self._key(enrollment)
        initial = bound_reservation(enrollment)
        encoded = _stored_state(initial)
        with self._transaction() as db:
            self._verify_namespace(db)
            row = db.execute("SELECT revision,ticket,attempt,enrollment,state FROM retained WHERE revision=? OR ticket=? OR attempt=?", key[:3]).fetchall()
            if row:
                if len(row) != 1 or row[0][:4] != key:
                    raise ValueError("RETENTION_ADMISSION_CONFLICT")
                # A replay cannot reset PREPARED or TERMINAL to BOUND.
                return _validated_state(row[0][4], enrollment).canonical()
            db.execute("INSERT INTO retained VALUES(?,?,?,?,?)", (*key, encoded))
            if self._read_raw(db, key) != encoded:
                raise ValueError("RETENTION_POSTCONDITION")
            return initial.canonical()

    def read(self, enrollment):
        key = self._key(enrollment)
        with self._transaction() as db:
            self._verify_namespace(db)
            return _validated_state(self._read_raw(db, key), enrollment).canonical()

    @staticmethod
    def _read_raw(db, key):
        row = db.execute("SELECT revision,ticket,attempt,enrollment,state FROM retained WHERE revision=?", (key[0],)).fetchone()
        if row is None or row[:4] != key:
            raise ValueError("RETENTION_ADMISSION_MISSING_OR_CONFLICT")
        return row[4]

    def compare_and_swap(self, current, retained_floor, requested):
        """Persist validated transition iff exact enrolled state still matches.

        Supplied floor is only a reference value. No independent
        authentication or protection against restoring this store is supplied.
        """
        if type(current) is not RetentionState:
            raise ValueError("RETENTION_STATE_REQUIRED")
        key = self._key(current.enrollment)
        desired = validate_retention_transition(current, retained_floor, requested)
        old, new = _stored_state(current), _stored_state(desired)
        with self._transaction() as db:
            self._verify_namespace(db)
            stored = self._read_raw(db, key)
            _validated_state(stored, current.enrollment)
            if stored != old:
                raise ValueError("RETENTION_CAS_STALE")
            result = db.execute("UPDATE retained SET state=? WHERE revision=? AND state=?", (new, key[0], old))
            if result.rowcount != 1:
                raise ValueError("RETENTION_CAS_STALE")
            if self._read_raw(db, key) != new:
                raise ValueError("RETENTION_POSTCONDITION")
        return desired.canonical()
