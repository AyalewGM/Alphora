"""Unresolved offline local venue evidence, not a receipt or posting authority.

The common owner must commit its guard before observing evidence, capture the
exact local simulator envelope before parsing, and commit this evidence under
that guard even if financial projection later rolls back. Only local synthetic
evidence is supported. No broker data, credentials, or network I/O. A returned
result is provisional until commit; failures must leave the guard latched.
No clearing, posting, evidence deletion, or release operation is provided.
"""
from hashlib import sha256
import json

from ._local_venue_events import _ident, _instant, _require_writer

QUARANTINE_TABLES = ("local_venue_quarantine_v1",)
_REASONS = frozenset(("MALFORMED", "CONFLICT", "PARTIAL",
                      "UNREPRESENTABLE", "UNVERIFIED"))


def _install_local_venue_quarantine(db):
    """Explicit one-time migration, on the owner's database; never commit."""
    _require_writer(db)
    db.execute("""CREATE TABLE local_venue_quarantine_v1 (
        capture_id TEXT NOT NULL,
        digest TEXT NOT NULL CHECK (length(digest)=64),
        captured_at TEXT NOT NULL,
        envelope_format TEXT NOT NULL,
        reason TEXT NOT NULL CHECK (reason IN ('MALFORMED','CONFLICT',
            'PARTIAL','UNREPRESENTABLE','UNVERIFIED')),
        payload BLOB NOT NULL CHECK (typeof(payload)='blob'),
        version INTEGER NOT NULL CHECK (version=1),
        PRIMARY KEY (capture_id, digest)
    ) WITHOUT ROWID""")


class _LocalVenueQuarantine:
    """Append-only evidence under a trusted, serialized owner transaction.

    capture_id is the owner's observation identity, NOT an asserted fill or
    order ID. Preserve differing payloads/metadata even under the same
    capture_id; exact capture retries are no-ops. The digest identifies an
    envelope for replay only, not its authenticity or financial correctness.
    Never use this table to infer a valid receipt or a reconciled balance.
    """

    def __init__(self, db, *, budget=None):
        self._db = db
        # Prototype compatibility only: the runtime owner must explicitly
        # supply a reviewed finite budget before wiring this component.
        if budget is not None:
            if (type(budget) is not tuple or len(budget) != 3
                    or any(type(n) is not int or not 0 < n < 2**31
                           for n in budget)
                    or budget[1] > budget[2]):
                raise ValueError("INVALID_LOCAL_VENUE_CAPTURE_BUDGET")
        self._budget = budget

    def snapshot(self):
        if self._budget is None:
            return tuple(tuple(row) for row in self._db.execute(
                "SELECT * FROM local_venue_quarantine_v1 "
                "ORDER BY capture_id,digest"))
        # One read statement: no race between counting and fetching rows.
        # Never materialize an individual over-budget BLOB in Python.
        max_rows, max_payload, max_total = self._budget
        rows, total = [], 0
        cursor = self._db.execute(
            "SELECT capture_id,digest,captured_at,envelope_format,reason,"
            "CASE WHEN length(payload)<=? THEN payload ELSE NULL END,version "
            "FROM local_venue_quarantine_v1 ORDER BY capture_id,digest LIMIT ?",
            (max_payload, max_rows + 1))
        try:
            for row in cursor:
                if len(rows) >= max_rows or type(row[5]) is not bytes:
                    raise ValueError("LOCAL_VENUE_CAPTURE_BUDGET_EXCEEDED")
                total += len(row[5])
                if total > max_total:
                    raise ValueError("LOCAL_VENUE_CAPTURE_BUDGET_EXCEEDED")
                rows.append(tuple(row))
        finally:
            cursor.close()
        return tuple(rows)

    def record(self, *, capture_id, captured_at, envelope_format, reason,
               payload):
        """Retain exact bytes, including empty/invalid envelopes.

        The owner supplies a stable capture timestamp and opaque bytes;
        this primitive does not serialize arbitrary Python objects, parse,
        round, redact or re-price them. Storage/serialization failure is
        unresolved evidence, never permission to clear the guard.
        """
        _require_writer(self._db)
        capture_id = _ident(capture_id)
        captured_at = _instant(captured_at)
        envelope_format = _ident(envelope_format)
        if (type(reason) is not str or reason not in _REASONS
                or type(payload) is not bytes):
            raise ValueError("INVALID_LOCAL_VENUE_CAPTURE")
        if self._budget is not None and len(payload) > self._budget[1]:
            raise ValueError("LOCAL_VENUE_CAPTURE_BUDGET_EXCEEDED")
        # Canonical metadata contains no literal NUL; separator is
        # unambiguous, and the original payload is not transformed.
        meta = json.dumps((1, capture_id, captured_at, envelope_format, reason),
                          ensure_ascii=True, separators=(",", ":")).encode("ascii")
        hasher = sha256(meta + b"\x00")
        hasher.update(payload)
        digest = hasher.hexdigest()
        row = (capture_id, digest, captured_at, envelope_format, reason, payload, 1)
        prior = self._db.execute(
            "SELECT * FROM local_venue_quarantine_v1 "
            "WHERE capture_id=? AND digest=?", row[:2]).fetchone()
        if prior is not None:
            if tuple(prior) != row:
                raise ValueError("LOCAL_VENUE_CAPTURE_DIGEST_CONFLICT")
            return False
        if self._budget is not None:
            max_rows, _, max_total = self._budget
            rows = self.snapshot()
            if (len(rows) >= max_rows
                    or sum(len(r[5]) for r in rows) + len(payload) > max_total):
                raise ValueError("LOCAL_VENUE_CAPTURE_BUDGET_EXCEEDED")
        self._db.execute(
            "INSERT INTO local_venue_quarantine_v1 VALUES (?,?,?,?,?,?,?)", row)
        return True
