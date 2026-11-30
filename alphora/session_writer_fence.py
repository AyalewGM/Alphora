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
            self._db.execute("""CREATE TABLE session_writer_events (
                sequence INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                action TEXT NOT NULL,
                work_id TEXT,
                receipt TEXT NOT NULL
            )""")
            self._db.execute(
                "INSERT INTO session_writer_events VALUES(1, ?, 'GENESIS', NULL, ?)",
                (self._session, self._genesis),
            )
            state, _, _ = self._read()
            return state

    def _read(self):
        try:
            rows = self._db.execute(
                "SELECT sequence,session_id,action,work_id,receipt "
                "FROM session_writer_events ORDER BY sequence"
            ).fetchall()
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
        self._db.execute(
            "INSERT INTO session_writer_events VALUES(?, ?, ?, ?, ?)",
            (state.revision + 1, self._session, action, ident, receipt),
        )
        return self._read()[0]

    @staticmethod
    def _revision(expected, actual):
        if type(expected) is not int or expected != actual:
            raise ValueError("STALE_SESSION_FENCE_REVISION")

    def snapshot(self):
        with self._transaction():
            return self._read()[0]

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
