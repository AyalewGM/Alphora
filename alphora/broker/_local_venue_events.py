"""Internal local paper venue event journal, not an execution authority.

Migration and all mutations use the common owner's SQLite connection.
No commit, external I/O, automatic replay, or admission decision occurs here.
An event returned by the venue must remain provisional until the owner commits
this journal together with the authoritative venue mutation. A CHECKING guard
alone does not make an in-memory fill durable. Trusted owner call sites must
supply the verified order/session/policy binding, and separately retain any
unresolved or malformed evidence. This is not an adapter or recovery engine.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import re

from .._exact_valuation import CASH_CAP, MAX_SHARES, encode_valuation, scaled
from .base import FillEvent

VENUE_EVENT_TABLES = ("local_venue_order_v1", "local_venue_fill_v1")
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z", re.ASCII)
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z", re.ASCII)


def _ident(value):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError("INVALID_LOCAL_VENUE_ID")
    return value


def _quantity(value):
    if type(value) is not int or not 0 < value <= MAX_SHARES:
        raise ValueError("INVALID_LOCAL_VENUE_QUANTITY")
    return value


def _money(value, *, positive=False):
    return encode_valuation(scaled(value, positive=positive, cap=CASH_CAP))


def _instant(value):
    if (type(value) is not datetime or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("INVALID_LOCAL_VENUE_TIME")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _require_writer(db):
    if not db.in_transaction:
        raise ValueError("LOCAL_VENUE_OWNER_TRANSACTION_REQUIRED")


def _install_local_venue_events(db):
    """One-time explicit migration under the migration owner; no implicit commit.

    No legacy data is fabricated. The integration owner must establish the
    migration/reopen and schema-verification gates before activation.
    """
    _require_writer(db)
    db.execute("""CREATE TABLE local_venue_order_v1 (
        broker_order_id TEXT PRIMARY KEY NOT NULL,
        client_order_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL,
        policy_revision TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        limit_price TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE local_venue_fill_v1 (
        fill_id TEXT PRIMARY KEY NOT NULL,
        broker_order_id TEXT NOT NULL REFERENCES local_venue_order_v1(broker_order_id),
        client_order_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        policy_revision TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        price TEXT NOT NULL,
        fee TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version = 1)
    ) WITHOUT ROWID""")


@dataclass(frozen=True)
class _LocalOrderBinding:
    broker_order_id: str
    client_order_id: str
    session_id: str
    policy_revision: str
    symbol: str
    side: str
    quantity: int
    limit_price: object

    def row(self):
        if (type(self.symbol) is not str or not _SYMBOL.fullmatch(self.symbol)
                or self.side not in ("BUY", "SELL")):
            raise ValueError("INVALID_LOCAL_VENUE_ORDER")
        return (_ident(self.broker_order_id), _ident(self.client_order_id),
                _ident(self.session_id), _ident(self.policy_revision),
                self.symbol, self.side, _quantity(self.quantity),
                _money(self.limit_price, positive=True))


class _LocalVenueEvents:
    """Noncommitting, append-only journal for one local financial database.

    IDs must be globally unique in this database, including across sides and
    sessions. The current volatile adapter's sequence is not a durable ID
    allocator; a reused ID with changed binding fails closed, never remaps.
    Only the trusted transaction owner may call these primitives.
    """

    def __init__(self, db):
        self._db = db

    def snapshot(self):
        return (
            tuple(tuple(r) for r in self._db.execute(
                "SELECT * FROM local_venue_order_v1 ORDER BY broker_order_id")),
            tuple(tuple(r) for r in self._db.execute(
                "SELECT * FROM local_venue_fill_v1 ORDER BY fill_id")),
        )

    def bind_order(self, binding, *, require_existing=False):
        """Persist immutable order identity; require_existing forbids insertion."""
        _require_writer(self._db)
        if type(binding) is not _LocalOrderBinding:
            raise ValueError("INVALID_LOCAL_VENUE_ORDER")
        row = binding.row()
        old = self._db.execute(
            "SELECT * FROM local_venue_order_v1 WHERE broker_order_id=? OR client_order_id=?",
            row[:2]).fetchall()
        if old:
            if len(old) == 1 and tuple(old[0]) == row:
                return False
            raise ValueError("LOCAL_VENUE_ORDER_ID_CONFLICT")
        if require_existing:
            raise ValueError("LOCAL_VENUE_ACCEPT_REPLAY_CONFLICT")
        self._db.execute(
            "INSERT INTO local_venue_order_v1 VALUES (?,?,?,?,?,?,?,?)", row)
        return True

    def record_fill(self, binding, event, *, require_existing=False):
        """Record exact receipt; return provisional inserted/exact-replay bool.

        With require_existing=True, validate exact replay without insertion.
        Never reject an otherwise identity-bound incurred receipt merely for
        breaching a planned stop, fee budget, or limit. Those are projection
        and quarantine concerns, not authorization to discard evidence.
        A malformed or conflicting receipt must be quarantined by the owner;
        this method does not clear reconciliation or post cash/positions.
        """
        _require_writer(self._db)
        if type(binding) is not _LocalOrderBinding or type(event) is not FillEvent:
            raise ValueError("INVALID_LOCAL_VENUE_EVENT")
        order = binding.row()
        old_order = self._db.execute(
            "SELECT * FROM local_venue_order_v1 WHERE broker_order_id=?",
            (order[0],)).fetchone()
        if old_order is None or tuple(old_order) != order:
            raise ValueError("UNVERIFIED_LOCAL_VENUE_ORDER")
        if (event.broker_order_id, event.client_order_id,
                event.symbol, event.side) != (order[0], order[1], order[4], order[5]):
            raise ValueError("LOCAL_VENUE_EVENT_ORDER_MISMATCH")
        row = (_ident(event.fill_id), order[0], order[1], order[2], order[3],
               order[4], order[5], _quantity(event.qty),
               _money(event.price, positive=True), _money(event.fee),
               _instant(event.occurred_at), 1)
        old = self._db.execute(
            "SELECT * FROM local_venue_fill_v1 WHERE fill_id=?", (row[0],)).fetchone()
        if old is not None:
            if tuple(old) == row:
                return False
            raise ValueError("LOCAL_VENUE_FILL_ID_CONFLICT")
        if require_existing:
            raise ValueError("LOCAL_VENUE_MISSING_COMMITTED_FILL")
        # Do not infer that exceeding the bound order quantity authorizes a
        # projection. The owner must retain such evidence in quarantine.
        prior = self._db.execute(
            "SELECT COALESCE(SUM(quantity),0) FROM local_venue_fill_v1 WHERE broker_order_id=?",
            (order[0],)).fetchone()[0]
        if prior + row[7] > order[6]:
            raise ValueError("LOCAL_VENUE_FILL_QUANTITY_CONFLICT")
        self._db.execute(
            "INSERT INTO local_venue_fill_v1 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
        return True
