"""Offline, single-intent authority-store prototype for #42.

Separate file demonstrates local CAS and interrupted append reconciliation,
NOT an independently administered monotonic witness. Caller must supply the
latest externally retained witness. No completion, settlement, runtime admission,
freeze authorization, or successor activation is provided here. DRAINING is a
one-way offline admission veto, not a settlement or freeze permit.
Never recover a missing witness by reading or re-enrolling this store.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import sqlite3

from .session_writer_fence import JournalAnchor, SessionWriterFence


@dataclass(frozen=True)
class PendingIntent:
    predecessor: JournalAnchor
    successor: JournalAnchor
    action: str
    work_id: str
    receipt: str


def _anchor_list(anchor):
    SessionWriterFence._validate_anchor(anchor)
    return [anchor.session_id, anchor.genesis_receipt, anchor.revision,
            anchor.history_digest]


def _encode(anchor, intent, draining=False):
    return json.dumps(
        ["alphora.session-authority.draining.v1" if draining else
         "alphora.session-authority.v1", _anchor_list(anchor),
         None if intent is None else [
             _anchor_list(intent.successor), intent.action,
             intent.work_id, intent.receipt]],
        ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    )


def _witness(payload):
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


class OfflineIntentAuthority:
    """One generation, one unresolved CLAIM intent, no effect authorization."""

    _SCHEMA = ("CREATE TABLE session_authority ("
               "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
               "payload TEXT NOT NULL)")

    def __init__(self, db):
        if not isinstance(db, sqlite3.Connection):
            raise ValueError("AUTHORITY_DATABASE_REQUIRED")
        self._db = db

    @staticmethod
    def _file(db):
        path = next((p for _, n, p in db.execute("PRAGMA database_list")
                     if n == "main"), "")
        if not path or not os.path.isfile(path):
            raise ValueError("AUTHORITY_FILE_REQUIRED")
        return path

    @contextmanager
    def _locked(self):
        if (self._db.in_transaction or
                getattr(self._db, "autocommit", None) is False):
            raise ValueError("AUTHORITY_TRANSACTION_REQUIRED")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._file(self._db)
            if (self._db.execute("PRAGMA main.journal_mode").fetchone()
                    not in (("delete",), ("truncate",), ("persist",), ("wal",))
                    or self._db.execute("PRAGMA main.synchronous").fetchone()
                    not in ((2,), (3,))):
                raise ValueError("AUTHORITY_UNSAFE_DURABILITY")
            yield
            self._db.execute("COMMIT")
            if self._db.in_transaction:
                raise ValueError("AUTHORITY_UNCOMMITTED")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def _rows(self):
        schema = self._db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_master "
            "WHERE lower(name)='session_authority' "
            "OR lower(tbl_name)='session_authority'"
        ).fetchall()
        if (schema != [("table", "session_authority",
                        "session_authority", self._SCHEMA)]
                or self._db.execute(
                    "SELECT 1 FROM temp.sqlite_master "
                    "WHERE lower(name)='session_authority' "
                    "OR lower(tbl_name)='session_authority'"
                ).fetchone() is not None):
            raise ValueError("AUTHORITY_SCHEMA_MISMATCH")
        return self._db.execute(
            "SELECT singleton,payload FROM main.session_authority"
        ).fetchall()

    def _read_record(self):
        rows = self._rows()
        if (len(rows) != 1 or rows[0][0] != 1
                or type(rows[0][1]) is not str):
            raise ValueError("AUTHORITY_UNAVAILABLE")
        payload = rows[0][1]
        try:
            domain, raw_anchor, raw_intent = json.loads(payload)
            anchor = JournalAnchor(*raw_anchor)
            SessionWriterFence._validate_anchor(anchor)
            intent = None
            if raw_intent is not None:
                raw_successor, action, work_id, receipt = raw_intent
                successor = JournalAnchor(*raw_successor)
                SessionWriterFence._validate_anchor(successor)
                SessionWriterFence._validate_event(action, work_id, receipt)
                if (action != "CLAIM"
                        or successor.session_id != anchor.session_id
                        or successor.genesis_receipt != anchor.genesis_receipt
                        or successor.revision != anchor.revision + 1):
                    raise ValueError("AUTHORITY_INVALID_INTENT")
                intent = PendingIntent(anchor, successor, action, work_id, receipt)
            draining = domain == "alphora.session-authority.draining.v1"
            if (domain not in ("alphora.session-authority.v1",
                               "alphora.session-authority.draining.v1")
                    or _encode(anchor, intent, draining) != payload):
                raise ValueError("AUTHORITY_INVALID_RECORD")
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError("AUTHORITY_INVALID_RECORD") from exc
        return anchor, intent, payload, draining

    def _read(self, expected_witness):
        anchor, intent, payload, draining = self._read_record()
        if (type(expected_witness) is not str
                or _witness(payload) != expected_witness):
            raise ValueError("AUTHORITY_WITNESS_MISMATCH")
        return anchor, intent, payload, draining

    @staticmethod
    def _validate_claim_intent(intent):
        if type(intent) is not PendingIntent or intent.action != "CLAIM":
            raise ValueError("AUTHORITY_INVALID_INTENT")
        _anchor_list(intent.predecessor)
        _anchor_list(intent.successor)
        SessionWriterFence._validate_event(intent.action, intent.work_id, intent.receipt)
        if (intent.successor.session_id != intent.predecessor.session_id
                or intent.successor.genesis_receipt != intent.predecessor.genesis_receipt
                or intent.successor.revision != intent.predecessor.revision + 1):
            raise ValueError("AUTHORITY_INVALID_INTENT")

    def _journal(self, journal_db, anchor):
        if os.path.samefile(self._file(self._db), self._file(journal_db)):
            raise ValueError("AUTHORITY_DISTINCT_FILE_REQUIRED")
        return SessionWriterFence(
            journal_db, session_id=anchor.session_id,
            genesis_receipt=anchor.genesis_receipt)

    def enroll(self, independently_retained_genesis, journal_db):
        """Explicit first enrollment only; returned witness is not external proof."""
        anchor = independently_retained_genesis
        _anchor_list(anchor)
        if anchor.revision != 1:
            raise ValueError("AUTHORITY_GENESIS_REQUIRED")
        with self._locked():
            self._journal(journal_db, anchor).verify_anchored_snapshot(anchor)
            self._db.execute(self._SCHEMA)
            payload = _encode(anchor, None)
            inserted = self._db.execute(
                "INSERT INTO main.session_authority VALUES(1,?)", (payload,))
            if inserted.rowcount != 1 or self._rows() != [(1, payload)]:
                raise ValueError("AUTHORITY_WRITE_MISMATCH")
            return _witness(payload)

    def reserve_claim(self, expected_witness, predecessor, journal_db, *,
                      work_id, command_receipt):
        """CAS pins a single local proposal; does not grant a dispatch permit."""
        return self._reserve_claim(expected_witness, predecessor, journal_db,
                                   work_id=work_id, command_receipt=command_receipt)

    def publish_claim(self, expected_witness, intent, journal_db):
        """Offline reference CAS of the full immutable intent before append.

        Caller retains the proposed intent and stable work ID before calling.
        A missing response must be recovered by exact read, not new publication.
        The SQLite file is only a test double for an independent authority.
        """
        self._validate_claim_intent(intent)
        return self._reserve_claim(
            expected_witness, intent.predecessor, journal_db,
            work_id=intent.work_id, command_receipt=intent.receipt,
            pinned_intent=intent)

    def _reserve_claim(self, expected_witness, predecessor, journal_db, *,
                       work_id, command_receipt, pinned_intent=None):
        with self._locked():
            anchor, pending, old, draining = self._read(expected_witness)
            if draining:
                raise ValueError("AUTHORITY_DRAINING")
            if pending is not None:
                raise ValueError("AUTHORITY_INTENT_PENDING")
            if anchor != predecessor:
                raise ValueError("AUTHORITY_PREDECESSOR_MISMATCH")
            successor = self._journal(journal_db, anchor).propose_anchored_append(
                anchor, action="CLAIM", work_id=work_id, receipt=command_receipt)
            intent = PendingIntent(anchor, successor, "CLAIM", work_id, command_receipt)
            if pinned_intent is not None and pinned_intent != intent:
                raise ValueError("AUTHORITY_PROPOSAL_MISMATCH")
            payload = _encode(anchor, intent)
            updated = self._db.execute(
                "UPDATE main.session_authority SET payload=? "
                "WHERE singleton=1 AND payload=?", (payload, old))
            if updated.rowcount != 1 or self._rows() != [(1, payload)]:
                raise ValueError("AUTHORITY_WRITE_MISMATCH")
            return _witness(payload), intent

    def recover_published_claim(self, enrollment_genesis, expected_intent):
        """Read-only exact operation recovery in the offline authority double.

        The full expected intent and enrollment must have been retained before
        publication. No local journal is consulted or modified. This is NOT
        authenticated latest-state evidence: the test double cannot detect
        restoration of its own store. Never use this to refresh a production
        witness or authorize effects. Missing records are not retry permission.
        """
        self._validate_claim_intent(expected_intent)
        _anchor_list(enrollment_genesis)
        if enrollment_genesis.revision != 1:
            raise ValueError("AUTHORITY_GENESIS_REQUIRED")
        with self._locked():
            anchor, pending, payload, _ = self._read_record()
            # This prototype supports only the initial, single pending claim.
            if anchor != enrollment_genesis:
                raise ValueError("AUTHORITY_ENROLLMENT_MISMATCH")
            if pending is None or pending.work_id != expected_intent.work_id:
                raise ValueError("AUTHORITY_OPERATION_NOT_FOUND")
            if pending != expected_intent:
                raise ValueError("AUTHORITY_OPERATION_CONFLICT")
            return _witness(payload), pending

    def propose_draining(self, expected_witness):
        """Compute an exact successor witness without changing either store.

        Retain this witness independently before the CAS. A lost response
        permits verification of that exact state, not a fresh enrollment.
        This is a local reference, not independent rollback protection.
        """
        with self._locked():
            anchor, pending, _, _ = self._read(expected_witness)
            return _witness(_encode(anchor, pending, True))

    def begin_draining(self, expected_witness, proposed_witness):
        """One-way CAS admission veto, preserving any pending immutable intent.

        No journal access, settlement, release, freeze or rollover permission.
        A replay requires the exact current draining witness; an obsolete
        predecessor witness is deliberately rejected.
        """
        with self._locked():
            anchor, pending, old, draining = self._read(expected_witness)
            payload = _encode(anchor, pending, True)
            successor = _witness(payload)
            if type(proposed_witness) is not str or proposed_witness != successor:
                raise ValueError("AUTHORITY_DRAIN_PROPOSAL_MISMATCH")
            if not draining:
                updated = self._db.execute(
                    "UPDATE main.session_authority SET payload=? "
                    "WHERE singleton=1 AND payload=?", (payload, old))
                if updated.rowcount != 1 or self._rows() != [(1, payload)]:
                    raise ValueError("AUTHORITY_WRITE_MISMATCH")
            return successor

    def reconcile_local(self, expected_witness, journal_db):
        """Reconcile exact pending append; retain the unresolved authority intent.

        Authority lock precedes journal lock. A crash after journal commit is
        recovered by exact replay. No external effect or completion is allowed.
        """
        with self._locked():
            anchor, pending, _, _ = self._read(expected_witness)
            if pending is None:
                raise ValueError("AUTHORITY_NO_PENDING_INTENT")
            return self._journal(journal_db, anchor).reconcile_anchored_append(
                pending.predecessor, pending.successor, action=pending.action,
                work_id=pending.work_id, receipt=pending.receipt)
