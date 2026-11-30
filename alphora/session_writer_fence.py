"""Inert durable writer-admission journal prototype for P0 #42.

Not installed in the book, ledger, venue or runner. Completion receipts are
caller assertions, not proof of settlement. Every future writer must acquire
a durable claim before any side effect and leave it unresolved on uncertainty.
A frozen generation never reopens here: activation of a successor requires a
separately reviewed atomic book/session/ledger/venue transition. This module
does not change existing session, policy or halt state.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import re
import sqlite3

_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _digest(value):
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValueError("INVALID_SESSION_FENCE_RECEIPT")
    return value


def _session(value):
    if type(value) is not str:
        raise ValueError("INVALID_SESSION_FENCE_SESSION")
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("INVALID_SESSION_FENCE_SESSION")


@dataclass(frozen=True)
class SessionFenceState:
    session_id: str
    revision: int
    pending: tuple[str, ...]
    freeze_receipt: str | None


@dataclass(frozen=True)
class JournalAnchor:
    """Versioned comparison value; not a signature or an authority."""
    session_id: str
    genesis_receipt: str
    revision: int
    history_digest: str


class SessionWriterFence:
    """One generation only, with an explicit genesis and durable work claims.

    Use a dedicated transaction-owning connection. No nested transaction is
    accepted: returning an admission whose commit can be rolled back later
    would allow untracked side effects. This is a prototype, not an installed
    writer gate; missing journal state is never interpreted as an empty fence.
    """

    def __init__(self, db: sqlite3.Connection, *, session_id, genesis_receipt):
        if not isinstance(db, sqlite3.Connection):
            raise ValueError("INVALID_SESSION_FENCE_DATABASE")
        self._db = db
        self._session = _session(session_id)
        self._genesis = _digest(genesis_receipt)

    _SCHEMA = """CREATE TABLE session_writer_events (
                sequence INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                action TEXT NOT NULL,
                work_id TEXT,
                receipt TEXT NOT NULL
            )"""

    def _verify_storage(self):
        # This is a local consistency guard, not authentication of the file
        # or protection against restoration of an older valid journal.
        databases = self._db.execute("PRAGMA database_list").fetchall()
        if not any(name == "main" and filename for _, name, filename in databases):
            raise ValueError("SESSION_FENCE_DURABLE_FILE_REQUIRED")
        mode = self._db.execute("PRAGMA main.journal_mode").fetchone()
        sync = self._db.execute("PRAGMA main.synchronous").fetchone()
        if (mode not in (("delete",), ("truncate",), ("persist",), ("wal",))
                or sync not in ((2,), (3,))):
            raise ValueError("SESSION_FENCE_UNSAFE_DURABILITY")
        if self._db.execute(
            "SELECT 1 FROM temp.sqlite_master "
            "WHERE lower(name)='session_writer_events' "
            "OR lower(tbl_name)='session_writer_events'"
        ).fetchone() is not None:
            raise ValueError("SESSION_FENCE_UNEXPECTED_SCHEMA")

    def _verify_schema(self):
        rows = self._db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_master "
            "WHERE lower(name)='session_writer_events' "
            "OR lower(tbl_name)='session_writer_events'"
        ).fetchall()
        if not rows:
            raise ValueError("SESSION_FENCE_UNAVAILABLE")
        if (len(rows) != 1 or rows[0][:3] != (
                "table", "session_writer_events", "session_writer_events")
                or type(rows[0][3]) is not str
                or " ".join(rows[0][3].split()) != " ".join(self._SCHEMA.split())):
            raise ValueError("SESSION_FENCE_UNEXPECTED_SCHEMA")

    def _rows(self):
        self._verify_schema()
        return self._db.execute(
            "SELECT sequence,session_id,action,work_id,receipt "
            "FROM main.session_writer_events ORDER BY sequence"
        ).fetchall()

    @contextmanager
    def _transaction(self):
        # Python 3.12+ autocommit=True makes Connection.commit() and
        # rollback() no-ops even after an explicit SQL BEGIN. Use matching
        # SQL boundaries in both that mode and legacy transaction control.
        # PEP 249 autocommit=False maintains an outer transaction and is
        # deliberately unsupported by this transaction-owning journal.
        if getattr(self._db, "autocommit", None) is False:
            raise ValueError("SESSION_FENCE_UNSUPPORTED_TRANSACTION")
        if self._db.in_transaction:
            raise ValueError("SESSION_FENCE_OUTER_TRANSACTION")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._verify_storage()
            yield
            self._db.execute("COMMIT")
            if self._db.in_transaction:
                raise ValueError("SESSION_FENCE_UNCOMMITTED_TRANSACTION")
        except BaseException:
            # SQLite can roll back automatically on certain errors.
            # Never return an admission after a failed commit; if rollback
            # itself fails, the owner must discard the connection.
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def bootstrap(self):
        """Explicit prototype genesis; never call to repair an existing store."""
        with self._transaction():
            if self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='session_writer_events'"
            ).fetchone() is not None:
                raise ValueError("SESSION_FENCE_ALREADY_EXISTS")
            self._db.execute(self._SCHEMA)
            inserted = self._db.execute(
                "INSERT INTO session_writer_events VALUES(1, ?, 'GENESIS', NULL, ?)",
                (self._session, self._genesis),
            )
            if (inserted.rowcount != 1 or self._rows() != [
                    (1, self._session, "GENESIS", None, self._genesis)]):
                raise ValueError("SESSION_FENCE_APPEND_MISMATCH")
            state, _, _ = self._read()
            return state

    def _read(self):
        try:
            rows = self._rows()
        except sqlite3.OperationalError as exc:
            raise ValueError("SESSION_FENCE_UNAVAILABLE") from exc
        if not rows or rows[0] != (1, self._session, "GENESIS", None, self._genesis):
            raise ValueError("SESSION_FENCE_CORRUPT")
        claims, completed = {}, {}
        frozen = None
        for revision, row in enumerate(rows[1:], start=2):
            sequence, session, action, ident, receipt = row
            if sequence != revision or session != self._session or frozen is not None:
                raise ValueError("SESSION_FENCE_CORRUPT")
            _digest(receipt)
            if action == "CLAIM":
                _digest(ident)
                if ident in claims:
                    raise ValueError("SESSION_FENCE_CORRUPT")
                claims[ident] = receipt
            elif action == "COMPLETE":
                _digest(ident)
                if ident not in claims or ident in completed:
                    raise ValueError("SESSION_FENCE_CORRUPT")
                completed[ident] = receipt
            elif action == "FREEZE":
                if ident is not None or claims.keys() != completed.keys():
                    raise ValueError("SESSION_FENCE_CORRUPT")
                frozen = receipt
            else:
                raise ValueError("SESSION_FENCE_CORRUPT")
        state = SessionFenceState(
            self._session, len(rows), tuple(sorted(claims.keys() - completed.keys())),
            frozen,
        )
        return state, claims, completed

    def _append(self, state, action, ident, receipt):
        before = self._rows()
        event = (state.revision + 1, self._session, action, ident, receipt)
        inserted = self._db.execute(
            "INSERT INTO session_writer_events VALUES(?, ?, ?, ?, ?)", event,
        )
        # A successful SQL statement or COMMIT alone is not evidence of
        # admission. Require the exact intended append and intact prefix.
        if (inserted.rowcount != 1 or len(before) != state.revision
                or self._rows() != before + [event]):
            raise ValueError("SESSION_FENCE_APPEND_MISMATCH")
        pending = set(state.pending)
        frozen = state.freeze_receipt
        if action == "CLAIM":
            pending.add(ident)
        elif action == "COMPLETE":
            pending.remove(ident)
        elif action == "FREEZE":
            frozen = receipt
        else:
            raise ValueError("SESSION_FENCE_APPEND_MISMATCH")
        expected = SessionFenceState(
            self._session, state.revision + 1, tuple(sorted(pending)), frozen,
        )
        actual = self._read()[0]
        if actual != expected:
            raise ValueError("SESSION_FENCE_APPEND_MISMATCH")
        return actual

    @staticmethod
    def _revision(expected, actual):
        if type(expected) is not int or expected != actual:
            raise ValueError("STALE_SESSION_FENCE_REVISION")

    def snapshot(self):
        with self._transaction():
            return self._read()[0]

    def _candidate_anchor(self, state):
        return self._anchor_rows(self._rows(), state.revision)

    def _anchor_rows(self, rows, revision):
        # Bind the entire ordered history, including completed work and
        # receipt identities, rather than only the derived pending set.
        # The domain string versions the deterministic serialization.
        encoded = json.dumps(
            ["alphora.session-writer-events.v1", rows],
            ensure_ascii=True, separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
        return JournalAnchor(
            self._session, self._genesis, revision,
            hashlib.sha256(encoded).hexdigest(),
        )

    def candidate_anchor(self):
        """Read a comparison value; never use this to establish trust in itself.

        A future authority must enroll genesis independently and maintain a
        monotonic, durable external anchor. Reading this DB cannot establish
        that its current history is the latest authorized one.
        """
        with self._transaction():
            return self._candidate_anchor(self._read()[0])

    def verify_anchored_snapshot(self, expected):
        """Compare with an independently obtained latest authoritative anchor.

        Only read-only consistency is established at the locked instant.
        This method does not authenticate the supplied anchor or authorize
        subsequent mutation, admission, completion or rollover. Missing or
        mismatched anchors fail closed; there is no repair or re-enrollment.
        """
        if (type(expected) is not JournalAnchor
                or type(expected.revision) is not int
                or expected.revision < 1):
            raise ValueError("SESSION_FENCE_INVALID_ANCHOR")
        _session(expected.session_id)
        _digest(expected.genesis_receipt)
        _digest(expected.history_digest)
        with self._transaction():
            state = self._read()[0]
            if self._candidate_anchor(state) != expected:
                raise ValueError("SESSION_FENCE_ANCHOR_MISMATCH")
            return state

    @staticmethod
    def _validate_anchor(anchor):
        if (type(anchor) is not JournalAnchor
                or type(anchor.revision) is not int
                or anchor.revision < 1):
            raise ValueError("SESSION_FENCE_INVALID_ANCHOR")
        _session(anchor.session_id)
        _digest(anchor.genesis_receipt)
        _digest(anchor.history_digest)

    @staticmethod
    def _validate_event(action, work_id, receipt):
        _digest(receipt)
        if type(action) is not str or action not in ("CLAIM", "COMPLETE", "FREEZE"):
            raise ValueError("SESSION_FENCE_INVALID_ACTION")
        if action == "FREEZE":
            if work_id is not None:
                raise ValueError("SESSION_FENCE_INVALID_ACTION")
        else:
            _digest(work_id)

    def _proposed_locked(self, state, claims, completed, rows, *,
                         action, work_id, receipt):
        if state.freeze_receipt is not None:
            raise ValueError("SESSION_FENCE_FROZEN")
        if action == "CLAIM" and work_id in claims:
            raise ValueError("SESSION_FENCE_WORK_REQUIRES_RECOVERY")
        if action == "COMPLETE":
            if work_id not in claims:
                raise ValueError("SESSION_FENCE_UNKNOWN_WORK")
            if work_id in completed:
                raise ValueError("SESSION_FENCE_WORK_REQUIRES_RECOVERY")
        if action == "FREEZE" and state.pending:
            raise ValueError("SESSION_FENCE_UNRESOLVED_WORK")
        revision = state.revision + 1
        event = (revision, self._session, action, work_id, receipt)
        return self._anchor_rows(rows + [event], revision)

    def propose_anchored_append(self, expected, *, action, work_id, receipt):
        """Compute the exact next anchor without writing or admitting work.

        The caller must obtain the expected anchor from an independent
        authority. This is only a proposal for an eventual durable CAS
        intent; it does not authenticate, publish, or authorize anything.
        Replays must reconcile the existing intent, not propose another event.
        """
        self._validate_anchor(expected)
        self._validate_event(action, work_id, receipt)
        with self._transaction():
            state, claims, completed = self._read()
            rows = self._rows()
            if self._anchor_rows(rows, state.revision) != expected:
                raise ValueError("SESSION_FENCE_ANCHOR_MISMATCH")
            return self._proposed_locked(
                state, claims, completed, rows,
                action=action, work_id=work_id, receipt=receipt)

    def reconcile_anchored_append(self, predecessor, successor, *,
                                  action, work_id, receipt):
        """Local half of a durable publication protocol, not writer admission.

        The coordinator must already have authenticated a current durable
        authority intent binding both anchors and the exact event. This
        method neither authenticates that intent nor publishes completion.
        Under one local write lock, append only the pinned transition or
        recognize its exact already-committed successor. The returned anchor
        is local evidence only; replay must never redispatch an effect.
        Any other history requires quarantine by the coordinator.
        """
        self._validate_anchor(predecessor)
        self._validate_anchor(successor)
        self._validate_event(action, work_id, receipt)
        if (successor.session_id != predecessor.session_id
                or successor.genesis_receipt != predecessor.genesis_receipt
                or successor.revision != predecessor.revision + 1):
            raise ValueError("SESSION_FENCE_INVALID_TRANSITION")
        event = (successor.revision, self._session, action, work_id, receipt)
        with self._transaction():
            state, claims, completed = self._read()
            rows = self._rows()
            actual = self._anchor_rows(rows, state.revision)
            if actual == successor:
                if (rows[-1] != event or
                        self._anchor_rows(rows[:-1], predecessor.revision)
                        != predecessor):
                    raise ValueError("SESSION_FENCE_TRANSITION_MISMATCH")
                return actual
            if actual != predecessor:
                raise ValueError("SESSION_FENCE_ANCHOR_MISMATCH")
            proposed = self._proposed_locked(
                state, claims, completed, rows,
                action=action, work_id=work_id, receipt=receipt)
            if proposed != successor:
                raise ValueError("SESSION_FENCE_TRANSITION_MISMATCH")
            appended = self._append(state, action, work_id, receipt)
            actual = self._candidate_anchor(appended)
            if actual != successor:
                raise ValueError("SESSION_FENCE_TRANSITION_MISMATCH")
            return actual

    def claim(self, work_id, command_receipt, *, expected_revision):
        """Admit new work once; duplicate claims must enter recovery instead."""
        _digest(work_id)
        _digest(command_receipt)
        with self._transaction():
            state, claims, _ = self._read()
            if state.freeze_receipt is not None:
                raise ValueError("SESSION_FENCE_FROZEN")
            if work_id in claims:
                raise ValueError("SESSION_FENCE_WORK_REQUIRES_RECOVERY")
            self._revision(expected_revision, state.revision)
            return self._append(state, "CLAIM", work_id, command_receipt)

    def complete(self, work_id, settlement_receipt):
        """Resolve an admitted claim only after externally proven settlement.

        An identical completion is idempotent. A different receipt is never
        accepted as a replacement. No timeout or automatic orphan cleanup.
        """
        _digest(work_id)
        _digest(settlement_receipt)
        with self._transaction():
            state, claims, completed = self._read()
            if work_id not in claims:
                raise ValueError("SESSION_FENCE_UNKNOWN_WORK")
            if work_id in completed:
                if completed[work_id] != settlement_receipt:
                    raise ValueError("SESSION_FENCE_CONFLICTING_COMPLETION")
                return state
            if state.freeze_receipt is not None:
                raise ValueError("SESSION_FENCE_FROZEN")
            return self._append(state, "COMPLETE", work_id, settlement_receipt)

    def freeze(self, transition_receipt, *, expected_revision):
        """Persist a one-way freeze only if no unresolved work remains."""
        _digest(transition_receipt)
        with self._transaction():
            state, _, _ = self._read()
            if state.freeze_receipt is not None:
                if (state.freeze_receipt == transition_receipt
                        and type(expected_revision) is int
                        and expected_revision == state.revision - 1):
                    return state
                raise ValueError("SESSION_FENCE_CONFLICTING_FREEZE")
            self._revision(expected_revision, state.revision)
            if state.pending:
                raise ValueError("SESSION_FENCE_UNRESOLVED_WORK")
            return self._append(state, "FREEZE", None, transition_receipt)
