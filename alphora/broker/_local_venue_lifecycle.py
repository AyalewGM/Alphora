"""Provisional lifecycle evidence for the trusted local financial writer.

No adapter, admission, acknowledgement or recovery authority. The owner must
stage venue state and commit before publication; schema/FK checks on every
connection and unresolved evidence quarantine remain integration requirements.
Only full fills of the current offline simulator are represented here.
"""
import hashlib
import json

from ._local_venue_events import (
    VENUE_EVENT_TABLES, _LocalOrderBinding, _LocalVenueEvents,
    _ident, _instant, _require_writer,
)
from .base import FillEvent

LIFECYCLE_TABLES = VENUE_EVENT_TABLES + ("local_venue_lifecycle_v1",)


def _full_fill_digest(row):
    """Bind canonical persisted receipt bytes, not authenticated provenance."""
    canonical = json.dumps(tuple(row), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(b"alphora-local-full-fill-v1\0" + canonical.encode("ascii")).hexdigest()


def _install_local_venue_lifecycle(db):
    _require_writer(db)
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("LOCAL_VENUE_FOREIGN_KEYS_REQUIRED")
    if any(db.execute("SELECT 1 FROM " + t + " LIMIT 1").fetchone()
           for t in VENUE_EVENT_TABLES):
        raise ValueError("LOCAL_VENUE_LEGACY_EVIDENCE_REQUIRES_REVIEW")
    db.execute("""CREATE TABLE local_venue_lifecycle_v1 (
        sequence INTEGER PRIMARY KEY CHECK (sequence > 0),
        event_id TEXT NOT NULL UNIQUE,
        broker_order_id TEXT NOT NULL REFERENCES local_venue_order_v1(broker_order_id),
        kind TEXT NOT NULL CHECK (kind IN ('ACCEPTED','FILLED','CANCELLED','EXPIRED')),
        occurred_at TEXT NOT NULL,
        fill_id TEXT UNIQUE REFERENCES local_venue_fill_v1(fill_id),
        fill_digest TEXT,
        CHECK ((kind='FILLED' AND fill_id IS NOT NULL
                    AND fill_digest IS NOT NULL AND length(fill_digest)=64)
            OR (kind!='FILLED' AND fill_id IS NULL AND fill_digest IS NULL))
    )""")


class _LocalVenueLifecycle:
    def __init__(self, db):
        self._db = db
        self._journal = _LocalVenueEvents(db)

    def snapshot(self):
        return self._journal.snapshot() + (tuple(tuple(r) for r in self._db.execute(
            "SELECT * FROM local_venue_lifecycle_v1 ORDER BY sequence")),)

    def _next(self):
        n = self._db.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM local_venue_lifecycle_v1"
        ).fetchone()[0]
        if n >= 2**63 - 1:
            raise ValueError("LOCAL_VENUE_SEQUENCE_EXHAUSTED")
        return n + 1

    def _event(self, event_id):
        row = self._db.execute(
            "SELECT * FROM local_venue_lifecycle_v1 WHERE event_id=?", (event_id,)
        ).fetchone()
        return None if row is None else tuple(row)

    def _append(self, row):
        self._db.execute(
            "INSERT INTO local_venue_lifecycle_v1 VALUES (?,?,?,?,?,?,?)", row)

    def _receipt_digest(self, fill_id):
        row = self._db.execute(
            "SELECT * FROM local_venue_fill_v1 WHERE fill_id=?", (fill_id,)
        ).fetchone()
        if row is None:
            raise ValueError("LOCAL_VENUE_MISSING_COMMITTED_FILL")
        return _full_fill_digest(row)

    def accept(self, *, event_id, client_order_id, session_id, policy_revision,
               symbol, side, quantity, limit_price, at):
        """Allocate identity and bind acceptance atomically; exact retry only."""
        _require_writer(self._db)
        event_id, at = _ident(event_id), _instant(at)
        old = self._event(event_id)
        seq = old[0] if old else self._next()
        broker_id = f"paper-{seq:08d}"
        binding = _LocalOrderBinding(broker_id, client_order_id, session_id,
                                     policy_revision, symbol, side, quantity,
                                     limit_price)
        row = (seq, event_id, broker_id, "ACCEPTED", at, None, None)
        if old is not None:
            if old != row or self._journal.bind_order(binding):
                raise ValueError("LOCAL_VENUE_ACCEPT_REPLAY_CONFLICT")
            return binding
        if not self._journal.bind_order(binding):
            raise ValueError("LOCAL_VENUE_UNSEQUENCED_ACCEPTANCE")
        self._append(row)
        return binding

    def terminate(self, binding, *, event_id, kind, at, fill=None):
        """Append terminal evidence; partial/conflicting receipts need quarantine."""
        _require_writer(self._db)
        if type(binding) is not _LocalOrderBinding:
            raise ValueError("INVALID_LOCAL_VENUE_ORDER")
        order = binding.row()
        event_id, at = _ident(event_id), _instant(at)
        if kind not in ("FILLED", "CANCELLED", "EXPIRED"):
            raise ValueError("INVALID_LOCAL_VENUE_TRANSITION")
        if kind == "FILLED":
            if (type(fill) is not FillEvent or fill.qty != order[6]
                    or _instant(fill.occurred_at) != at):
                raise ValueError("INVALID_LOCAL_FULL_FILL")
            fill_id = _ident(fill.fill_id)
        else:
            if fill is not None:
                raise ValueError("UNEXPECTED_LOCAL_FILL")
            fill_id = None
        persisted = self._db.execute(
            "SELECT * FROM local_venue_order_v1 WHERE broker_order_id=?",
            (order[0],)).fetchone()
        if persisted is None or tuple(persisted) != order:
            raise ValueError("UNVERIFIED_LOCAL_VENUE_ORDER")
        old = self._event(event_id)
        seq = old[0] if old else self._next()
        row = (seq, event_id, order[0], kind, at, fill_id)
        if old is not None:
            if old[:6] != row:
                raise ValueError("LOCAL_VENUE_TRANSITION_REPLAY_CONFLICT")
            if fill is not None and self._journal.record_fill(binding, fill):
                raise ValueError("LOCAL_VENUE_MISSING_COMMITTED_FILL")
            digest = self._receipt_digest(fill_id) if fill is not None else None
            if len(old) != 7 or old[6] != digest:
                raise ValueError("LOCAL_VENUE_FILL_DIGEST_MISMATCH")
            return False
        latest = self._db.execute(
            "SELECT * FROM local_venue_lifecycle_v1 WHERE broker_order_id=? "
            "ORDER BY sequence DESC LIMIT 1", (order[0],)).fetchone()
        if latest is None or latest[3] != "ACCEPTED" or at < latest[4]:
            raise ValueError("LOCAL_VENUE_TRANSITION_CONFLICT")
        if self._db.execute(
            "SELECT 1 FROM local_venue_fill_v1 WHERE broker_order_id=?",
            (order[0],)).fetchone() is not None:
            raise ValueError("LOCAL_VENUE_UNSEQUENCED_FILL")
        if fill is not None and not self._journal.record_fill(binding, fill):
            raise ValueError("LOCAL_VENUE_UNSEQUENCED_FILL")
        digest = self._receipt_digest(fill_id) if fill is not None else None
        self._append(row + (digest,))
        return True
