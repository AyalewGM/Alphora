"""Durable, offline order-lifecycle ledger for PAPER order intents.

This module records the lifecycle of hypothetical paper orders only. It is not
an OMS connected to a venue, a broker adapter, a market data feed, a cash
accountant, or a risk approval. No method contacts a network or any brokerage;
"SENT"/"ACKED"/"FILLED" are durable records of caller or adapter assertions,
not verified venue facts. Cash reservation and release remain the separate
OfflineReservations book's responsibility; atomic coupling of cash and order
state is a later manager milestone. See docs/BROKER_ADAPTER.md.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
import json
import re
import sqlite3
from time import monotonic, sleep

from ._financial_transaction import _legacy_financial_write, _reject_receipt_store

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_ORDER_ID = re.compile(r"[0-9a-f]{64}\Z")
_EVENT_ID = re.compile(r"[0-9a-f]{64}\Z")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")
_SESSION = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_SIDES = frozenset({"BUY", "SELL"})
_ORDER_TYPES = frozenset({"LIMIT"})
_TIF = frozenset({"DAY"})
_TERMINAL = frozenset({"FILLED", "CANCELLED", "REJECTED", "EXPIRED"})
_OPEN = frozenset({"CREATED", "SENT", "ACKED", "PARTIALLY_FILLED", "CANCEL_PENDING"})
_STATUSES = _TERMINAL | _OPEN
_TRANSITIONS = {
    "CREATED": frozenset({"SENT", "CANCELLED", "REJECTED"}),
    "SENT": frozenset({"ACKED", "REJECTED", "CANCELLED"}),
    "ACKED": frozenset({"PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING",
                        "REJECTED", "EXPIRED"}),
    "PARTIALLY_FILLED": frozenset({"PARTIALLY_FILLED", "FILLED",
                                   "CANCEL_PENDING", "EXPIRED"}),
    "CANCEL_PENDING": frozenset({"CANCELLED", "FILLED", "EXPIRED"}),
    "FILLED": frozenset(), "CANCELLED": frozenset(),
    "REJECTED": frozenset(), "EXPIRED": frozenset(),
}
_FILLABLE = frozenset({"ACKED", "PARTIALLY_FILLED", "CANCEL_PENDING"})
_EVENT_KINDS = frozenset({"CREATED", "SENT", "ACKED", "FILL",
                          "CANCEL_REQUESTED", "CANCELLED", "REJECTED", "EXPIRED"})
_GENESIS = "0" * 64
_MAX_DETAIL_BYTES = 8192


def _configure_wal(db):
    """Require WAL with bounded retry when concurrent openers hold SQLite locks.

    SQLite's busy_timeout does not guarantee that a simultaneous journal-mode
    PRAGMA will wait. Retry *only* SQLite BUSY/LOCKED, never disk or integrity
    errors. The five-second retry window fails closed on persistent locks;
    each individual SQLite statement may also wait for its busy timeout.
    """
    deadline = monotonic() + 5.0
    while True:
        try:
            row = db.execute("PRAGMA journal_mode=WAL").fetchone()
            if (row is None or len(row) != 1
                    or not isinstance(row[0], str) or row[0].lower() != "wal"):
                raise LedgerIntegrityError("WAL_MODE_REQUIRED")
            return
        except sqlite3.OperationalError as exc:
            error_code = getattr(exc, "sqlite_errorcode", None)
            if (type(error_code) is not int
                    or (error_code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            sleep(min(0.02, remaining))


class LedgerIntegrityError(RuntimeError):
    """Persisted order ledger no longer satisfies its structural invariants."""


@dataclass(frozen=True)
class OrderView:
    client_order_id: str
    symbol: str
    side: str
    qty: int
    order_type: str
    limit_price: D
    stop_price: D | None
    time_in_force: str
    status: str
    filled: int
    broker_order_id: str | None
    terminal_reason: str | None
    session_id: str
    mode: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class FillView:
    fill_id: str
    client_order_id: str
    qty: int
    price: D
    fee: D
    occurred_at: datetime


def _money(value, *, positive=True):
    return isinstance(value, D) and value.is_finite() and (value > 0 if positive else value >= 0)


def _shares(value):
    return type(value) is int and 0 < value <= 1_000_000_000


def _aware(value):
    return (isinstance(value, datetime) and value.tzinfo is not None
            and value.utcoffset() is not None)


def _iso(value):
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(text):
    if not isinstance(text, str):
        raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise LedgerIntegrityError("LEDGER_STATE_CORRUPT") from exc
    if not _aware(parsed):
        raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
    return parsed


def _decimal(text):
    try:
        return D(text)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise LedgerIntegrityError("LEDGER_STATE_CORRUPT") from exc


def _session_date(value):
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _detail(value):
    if not isinstance(value, dict) or len(value) > 64:
        raise ValueError("INVALID_EVENT_DETAIL")
    for key, item in value.items():
        if (not isinstance(key, str) or not _ID.fullmatch(key)
                or (item is not None and type(item) not in (str, int, bool))):
            raise ValueError("INVALID_EVENT_DETAIL")
    return value


def _canonical_event(client_order_id, kind, detail, occurred_at):
    normalized = {
        "client_order_id": client_order_id, "kind": kind,
        "detail": _detail(detail), "occurred_at": _iso(occurred_at),
    }
    try:
        data = json.dumps(normalized, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("INVALID_EVENT_DETAIL") from exc
    if len(data.encode("utf-8")) > _MAX_DETAIL_BYTES:
        raise ValueError("EVENT_DETAIL_TOO_LARGE")
    return data, sha256(data.encode("utf-8")).hexdigest()


def _digest(previous, canonical):
    return sha256((previous + "\n" + canonical).encode("utf-8")).hexdigest()


def _created_detail_matches(actual, legacy_detail, originating_session):
    """V2 binds session identity into the hashed CREATED receipt.

    Retain byte-identical legacy receipts under the existing single-session
    verifier. Before rollover the common owner must independently pin legacy
    historical origin. This helper never authorizes a new session or replay.
    """
    if actual == legacy_detail:
        return True
    return (type(actual.get("receipt_version")) is int
            and actual == {**legacy_detail, "receipt_version": 2,
                           "originating_session": originating_session})


class OrderLedger:
    """SQLite-transactional paper order ledger; no execution methods exist.

    Each public mutation re-runs structural and hash-chain verification of the
    persisted ledger before writing, in the spirit of OfflineReservations: a
    corrupted store must fail closed before new records are accepted. This is
    casual-tamper detection, not a cryptographic trust anchor.
    """

    def __init__(self, path, *, session_id: str):
        if (not isinstance(path, (str, Path)) or not str(path).strip()
                or str(path).lower().startswith("file:")
                or str(path) == ":memory:" or "\x00" in str(path)):
            raise ValueError("DURABLE_PATH_REQUIRED")
        if not _session_date(session_id):
            raise ValueError("INVALID_SESSION_ID")
        self._session = session_id
        self._db = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        try:
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA foreign_keys=ON")
            # Do not persistently reconfigure an observed protected store.
            # The transaction writer repeats this check under its lock.
            _reject_receipt_store(self._db)
            _configure_wal(self._db)
            self._db.execute("PRAGMA synchronous=FULL")
            with self._write():
                self._initialize_locked(session_id=session_id)
        except BaseException:
            self._db.close()
            raise

    def _initialize_locked(self, *, session_id):
        """Initialize or validate under the caller's active writer; never commit."""
        if not self._db.in_transaction:
            raise ValueError("LEDGER_TRANSACTION_REQUIRED")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS ledger_meta "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._db.execute("""CREATE TABLE IF NOT EXISTS orders (
                    client_order_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL, side TEXT NOT NULL,
                    qty INTEGER NOT NULL CHECK(qty>0),
                    order_type TEXT NOT NULL, limit_price TEXT NOT NULL,
                    stop_price TEXT, time_in_force TEXT NOT NULL,
                    status TEXT NOT NULL, filled INTEGER NOT NULL DEFAULT 0,
                    broker_order_id TEXT, terminal_reason TEXT,
                    session_id TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'paper',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS order_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    client_order_id TEXT NOT NULL REFERENCES orders(client_order_id),
                    canonical TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    record_hash TEXT NOT NULL
                )""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS order_fills (
                    fill_id TEXT PRIMARY KEY,
                    client_order_id TEXT NOT NULL REFERENCES orders(client_order_id),
                    qty INTEGER NOT NULL CHECK(qty>0),
                    price TEXT NOT NULL, fee TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                )""")
        meta = dict(self._db.execute("SELECT key,value FROM ledger_meta"))
        if not meta:
            if (self._db.execute("SELECT 1 FROM orders LIMIT 1").fetchone()
                    or self._db.execute("SELECT 1 FROM order_events LIMIT 1").fetchone()
                    or self._db.execute("SELECT 1 FROM order_fills LIMIT 1").fetchone()):
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            self._db.execute(
                "INSERT INTO ledger_meta(key,value) VALUES('session_id',?)",
                (session_id,))
        elif set(meta) != {"session_id"} or meta["session_id"] != session_id:
            raise ValueError("LEDGER_REOPEN_MISMATCH")
        self._verify()


    @contextmanager
    def _write(self):
        with _legacy_financial_write(self._db, reject_receipt_store=True):
            yield

    def close(self):
        self._db.close()

    @property
    def session_id(self):
        return self._session

    # ---- persistence verification -------------------------------------

    def _verify(self):
        """Legacy active-session verifier; never follows a segment boundary."""
        return self._verify_rows()

    def _verify_settled_segment_rows_locked(self, expected_catalog, *, pins):
        """Replay actual settled ledger rows against retained V3 history.

        Read-only prerequisite for a future common rollover owner. The owner
        must independently authenticate pins, verify the complete financial
        commitment, venue/cursor economics, policy and veto, and own the
        transaction. No metadata advance or order admission is authorized.
        Initially support zero legacy events and fully settled single fills.
        """
        from ._segment_receipt_persistence_v3 import _segment_history_locked
        from ._receipt_transition_v2 import _ReceiptV2

        history = _segment_history_locked(self._db, expected_catalog, pins=pins)
        if pins["pinned_scope"][3] != self._session:
            raise LedgerIntegrityError("LEDGER_SEGMENT_HISTORY_UNVERIFIED")
        payload = json.dumps({
            "domain": "alphora-order-origin-history-v1",
            "session_id": pins["genesis_scope"][3],
            "event_count": 0,
            "tip": _GENESIS,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if sha256(payload.encode("ascii")).hexdigest() != pins["origin_history_receipt"]:
            raise LedgerIntegrityError("LEDGER_SEGMENT_HISTORY_UNVERIFIED")
        origins, settled = {}, set()
        for receipt in history:
            if type(receipt) is _ReceiptV2:
                if receipt.kind.startswith("admit-"):
                    origins[receipt.order] = (receipt.scope[3], receipt.kind[6:].upper())
                elif receipt.kind.startswith("settle-"):
                    settled.add(receipt.order)
        # History verification already checks links, scope, unique identities
        # and no pending at boundaries. Reject even current pending orders here.
        if set(origins) != settled:
            raise LedgerIntegrityError("LEDGER_SEGMENT_HISTORY_UNVERIFIED")
        return self._verify_rows(settled_origins=origins)

    def _verify_rows(self, *, settled_origins=None):
        """Common lifecycle replay; public callers retain the V1 restriction."""
        meta = dict(self._db.execute("SELECT key,value FROM ledger_meta"))
        if (set(meta) != {"session_id"} or not _session_date(meta["session_id"])
                or meta["session_id"] != self._session):
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        orders = {}
        unmatched_created = {}
        replayed = {}
        for row in self._db.execute(
            "SELECT client_order_id,symbol,side,qty,order_type,limit_price,"
            "stop_price,time_in_force,status,filled,broker_order_id,"
            "terminal_reason,session_id,mode,created_at,updated_at FROM orders"
        ):
            view = self._row_view(row)
            coherent = {
                "CREATED": view.filled == 0 and view.broker_order_id is None,
                "SENT": view.filled == 0 and view.broker_order_id is None,
                "ACKED": view.filled == 0 and view.broker_order_id is not None,
                "PARTIALLY_FILLED": (0 < view.filled < view.qty
                                     and view.broker_order_id is not None),
                "CANCEL_PENDING": (view.filled < view.qty
                                   and view.broker_order_id is not None),
                "FILLED": (view.filled == view.qty
                           and view.broker_order_id is not None),
                "CANCELLED": view.filled < view.qty,
                "REJECTED": (view.filled == 0
                             and isinstance(view.terminal_reason, str)
                             and bool(view.terminal_reason)),
                "EXPIRED": (view.filled < view.qty
                            and view.broker_order_id is not None),
            }[view.status]
            valid_origin = (view.session_id == meta["session_id"]
                            if settled_origins is None else
                            settled_origins.get(view.client_order_id) ==
                            (view.session_id, view.side) and view.status == "FILLED")
            if (not coherent or not valid_origin
                    or view.created_at > view.updated_at
                    or (view.terminal_reason is not None
                        and view.status != "REJECTED")):
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            orders[view.client_order_id] = view
            # Bind the immutable order identity to the original local receipt,
            # using the same persisted representations as create().
            unmatched_created[view.client_order_id] = ({
                "symbol": view.symbol, "side": view.side, "qty": view.qty,
                "limit_price": row[5], "stop_price": row[6],
                "time_in_force": view.time_in_force,
            }, row[14])
        if settled_origins is not None and set(orders) != set(settled_origins):
            raise LedgerIntegrityError("LEDGER_SEGMENT_HISTORY_UNVERIFIED")
        fill_totals = {}
        # Every materialized fill must correspond to exactly one canonical
        # FILL event. Retain its persisted textual amounts and occurrence
        # timestamp: the writer records these same representations in both.
        # This is consistency checking, not authenticated external evidence.
        unmatched_fills = {}
        for row in self._db.execute(
            "SELECT fill_id,client_order_id,qty,price,fee,occurred_at FROM order_fills"
        ):
            fill = self._fill_view(row)
            order = orders.get(fill.client_order_id)
            if (order is None
                    or (settled_origins is None and order.session_id != meta["session_id"])
                    or (settled_origins is not None and fill.client_order_id in fill_totals)
                    or (order.side == "BUY" and fill.price > order.limit_price)
                    or (order.side == "SELL" and fill.price < order.limit_price)):
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            unmatched_fills[fill.fill_id] = (fill.client_order_id, {
                "fill_id": fill.fill_id, "qty": fill.qty, "price": row[3],
                "fee": row[4], "occurred_at": row[5],
            })
            key = fill.client_order_id
            fill_totals[key] = fill_totals.get(key, 0) + fill.qty
        for order in orders.values():
            if fill_totals.get(order.client_order_id, 0) != order.filled:
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        rows = self._db.execute(
            "SELECT sequence,event_id,client_order_id,canonical,previous_hash,"
            "record_hash FROM order_events ORDER BY sequence").fetchall()
        checkpoint = self._db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='order_events'").fetchone()
        issued = checkpoint[0] if checkpoint else 0
        retained = rows[-1][0] if rows else 0
        if type(issued) is not int or issued != retained:
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        previous = _GENESIS
        last_origin = None
        for expected, (sequence, event_id, order_id, canonical, prev, digest) in enumerate(rows, 1):
            try:
                obj = json.loads(canonical)
                valid = (isinstance(obj, dict)
                         and obj.get("client_order_id") == order_id
                         and order_id in orders
                         and isinstance(event_id, str)
                         and _EVENT_ID.fullmatch(event_id)
                         and obj.get("kind") in _EVENT_KINDS
                         and _detail(obj.get("detail")) is obj["detail"]
                         and _aware(_parse_dt(obj.get("occurred_at")))
                         and event_id == sha256(canonical.encode("utf-8")).hexdigest()
                         and json.dumps(obj, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=True, allow_nan=False) == canonical)
            except (ValueError, TypeError, LedgerIntegrityError):
                valid = False
            if (not valid or sequence != expected or prev != previous
                    or digest != _digest(previous, canonical)):
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            if settled_origins is not None:
                origin = orders[order_id].session_id
                if last_origin is not None and origin < last_origin:
                    raise LedgerIntegrityError("LEDGER_SEGMENT_HISTORY_UNVERIFIED")
                last_origin = origin
            if order_id in unmatched_created:
                # The first event for every order must be its unique CREATED.
                # V1 bytes retained; V2 also binds the originating session.
                # Single-session row checks remain mandatory for both.
                legacy, created_at = unmatched_created.pop(order_id)
                if (obj["kind"] != "CREATED"
                        or type(obj["detail"].get("qty")) is not int
                        or obj["occurred_at"] != created_at
                        or (settled_origins is not None and
                            (type(obj["detail"].get("receipt_version")) is not int
                             or obj["detail"]["receipt_version"] != 2))
                        or not _created_detail_matches(
                            obj["detail"], legacy, orders[order_id].session_id)):
                    raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            elif obj["kind"] == "CREATED":
                raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            if obj["kind"] == "FILL":
                detail = obj["detail"]
                fill_id = detail.get("fill_id")
                if (type(fill_id) is not str or type(detail.get("qty")) is not int
                        or unmatched_fills.pop(fill_id, None) != (order_id, detail)):
                    raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
            if obj["kind"] == "CREATED":
                replayed[order_id] = replace(
                    orders[order_id], status="CREATED", filled=0,
                    broker_order_id=None, terminal_reason=None,
                    updated_at=orders[order_id].created_at)
            else:
                replayed[order_id] = self._replay_lifecycle(replayed[order_id], obj)
            previous = digest
        if any(replayed[key].broker_order_id != view.broker_order_id
               for key, view in orders.items() if key in replayed):
            raise LedgerIntegrityError("ACK_RECEIPT_DIVERGENCE")
        if unmatched_fills or unmatched_created or replayed != orders:
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        return orders

    def _require_origin_history_locked(self, *, expected_session,
                                       legacy_prefix_count, expected_prefix_receipt):
        """Verify an independently retained legacy-history boundary.

        The pin binds the originating session, exact event count and chain tip
        (including every historical order ID and receipt). All CREATED events
        after that boundary must use V2. This is a read-only prerequisite on
        the caller's serialized transaction, NOT a source of trust, permission
        to roll over, or a replacement for the common financial-owner pin.
        The current single-session restrictions remain in _verify().
        """
        # Do not initialize SQLite's temp database on an otherwise clean
        # connection: common-owner financial commitments require main only.
        databases = [row[1] for row in self._db.execute("PRAGMA database_list")]
        if (not self._db.in_transaction
                or [name for name in databases if name != "temp"] != ["main"]
                or ("temp" in databases and self._db.execute(
                    "SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone())):
            raise LedgerIntegrityError("ORIGIN_HISTORY_TRANSACTION_REQUIRED")
        if (not _session_date(expected_session)
                or expected_session != self._session
                or type(legacy_prefix_count) is not int
                or not 0 <= legacy_prefix_count <= 2**63 - 1
                or type(expected_prefix_receipt) is not str
                or not _EVENT_ID.fullmatch(expected_prefix_receipt)):
            raise LedgerIntegrityError("ORIGIN_HISTORY_PIN_INVALID")
        self._verify()
        if legacy_prefix_count:
            row = self._db.execute(
                "SELECT record_hash FROM main.order_events WHERE sequence=?",
                (legacy_prefix_count,)).fetchone()
            if row is None:
                raise LedgerIntegrityError("ORIGIN_HISTORY_PIN_MISMATCH")
            tip = row[0]
        else:
            tip = _GENESIS
        payload = json.dumps({
            "domain": "alphora-order-origin-history-v1",
            "session_id": expected_session,
            "event_count": legacy_prefix_count,
            "tip": tip,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if sha256(payload.encode("ascii")).hexdigest() != expected_prefix_receipt:
            raise LedgerIntegrityError("ORIGIN_HISTORY_PIN_MISMATCH")
        for (canonical,) in self._db.execute(
                "SELECT canonical FROM main.order_events WHERE sequence>? "
                "ORDER BY sequence", (legacy_prefix_count,)):
            event = json.loads(canonical)
            if (event["kind"] == "CREATED"
                    and type(event["detail"].get("receipt_version")) is not int):
                raise LedgerIntegrityError("ORIGIN_HISTORY_VERSION_DOWNGRADE")

    @staticmethod
    def _replay_lifecycle(view, event):
        """Derive the materialized state from the writer's legal event sequence.

        Receipt sequence, not venue occurrence time, defines lifecycle order.
        Delayed fills and idempotent acknowledgments need not introduce new
        events; no historical receipt may be used to rewind materialized state.
        """
        kind, detail = event["kind"], event["detail"]
        now = _parse_dt(event["occurred_at"])
        target, filled = kind, view.filled
        broker_id, reason = view.broker_order_id, view.terminal_reason
        valid = now >= view.created_at
        if kind in ("SENT", "EXPIRED", "CANCEL_REQUESTED"):
            valid = valid and detail == {}
            if kind == "CANCEL_REQUESTED":
                target = "CANCEL_PENDING"
        elif kind == "ACKED":
            broker_id = detail.get("broker_order_id")
            valid = (valid and set(detail) == {"broker_order_id"}
                     and isinstance(broker_id, str) and _ID.fullmatch(broker_id))
        elif kind == "REJECTED":
            reason = detail.get("reason")
            valid = (valid and isinstance(reason, str) and bool(reason.strip())
                     and len(reason) <= 256
                     and (set(detail) == {"reason"}
                          or (set(detail) == {"reason", "local_created_veto"}
                              and detail["local_created_veto"] is True
                              and view.status == "CREATED")))
        elif kind == "CANCELLED":
            valid = (valid and (
                (detail == {"venue": "local"} and view.status == "CREATED")
                or (set(detail) == {"confirmed_absent"}
                    and type(detail["confirmed_absent"]) is bool
                    and (view.status != "SENT" or detail["confirmed_absent"]))))
        elif kind == "FILL":
            # Quantity, price, fee and identity already bind to the unique
            # materialized receipt in _verify, prior to lifecycle replay.
            filled += detail["qty"]
            valid = valid and view.status in _FILLABLE and filled <= view.qty
            target = ("FILLED" if filled == view.qty else
                      "CANCEL_PENDING" if view.status == "CANCEL_PENDING" else
                      "PARTIALLY_FILLED")
        else:
            valid = False
        pending_partial = (kind == "FILL" and view.status == "CANCEL_PENDING"
                           and target == "CANCEL_PENDING")
        if not valid or (not pending_partial and target not in _TRANSITIONS[view.status]):
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        return replace(view, status=target, filled=filled,
                       broker_order_id=broker_id, terminal_reason=reason,
                       updated_at=now)

    def _row_view(self, row):
        (order_id, symbol, side, qty, order_type, limit, stop, tif, status,
         filled, broker_id, reason, session, mode, created, updated) = row
        limit_d = _decimal(limit)
        stop_d = _decimal(stop) if stop is not None else None
        if (not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id)
                or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or side not in _SIDES or not _shares(qty)
                or type(filled) is not int or not 0 <= filled <= qty
                or order_type not in _ORDER_TYPES or not _money(limit_d)
                or (stop_d is not None and not _money(stop_d))
                or (side == "BUY" and stop_d is not None and stop_d >= limit_d)
                or tif not in _TIF or status not in _STATUSES
                or (broker_id is not None
                    and (not isinstance(broker_id, str) or not _ID.fullmatch(broker_id)))
                or (reason is not None
                    and (not isinstance(reason, str) or len(reason) > 256))
                or not _session_date(session) or mode != "paper"):
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        return OrderView(order_id, symbol, side, qty, order_type, limit_d, stop_d,
                         tif, status, filled, broker_id, reason, session, mode,
                         _parse_dt(created), _parse_dt(updated))

    def _fill_view(self, row):
        fill_id, order_id, qty, price, fee, occurred = row
        price_d, fee_d = _decimal(price), _decimal(fee)
        if (not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                or not _shares(qty) or not _money(price_d)
                or not _money(fee_d, positive=False)):
            raise LedgerIntegrityError("LEDGER_STATE_CORRUPT")
        return FillView(fill_id, order_id, qty, price_d, fee_d, _parse_dt(occurred))

    def _order_row(self, client_order_id):
        row = self._db.execute(
            "SELECT client_order_id,symbol,side,qty,order_type,limit_price,"
            "stop_price,time_in_force,status,filled,broker_order_id,"
            "terminal_reason,session_id,mode,created_at,updated_at "
            "FROM orders WHERE client_order_id=?", (client_order_id,)).fetchone()
        if row is None:
            raise ValueError("UNKNOWN_ORDER")
        return self._row_view(row)

    def _capture_unchanged_rows(self, client_order_id):
        """Exact ledger rows outside the intended order mutation.

        Capture under the existing writer transaction, before the first
        mutation. This is a local permitted-write-set check, not authenticated
        history or an authorization capability. Full-history scans are O(n).
        """
        return (
            self._db.execute(
                "SELECT * FROM orders WHERE client_order_id<>? "
                "ORDER BY client_order_id", (client_order_id,)).fetchall(),
            self._db.execute("SELECT * FROM order_fills ORDER BY fill_id").fetchall(),
            self._db.execute("SELECT * FROM ledger_meta ORDER BY key").fetchall(),
            self._db.execute(
                "SELECT sequence,event_id,client_order_id,canonical,previous_hash,"
                "record_hash FROM order_events ORDER BY sequence").fetchall(),
        )

    def _transaction_rows(self):
        """Read-only exact component state for the shared transaction seam."""
        self._verify()
        return (tuple(tuple(rows) for rows in self._capture_unchanged_rows("")),
                self._db.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='order_events'").fetchone())

    def _verify_unchanged_rows(self, client_order_id, before, kind, detail, now):
        orders, fills, meta, history = before
        canonical, event_id = _canonical_event(client_order_id, kind, detail, now)
        sequence, previous = (history[-1][0], history[-1][-1]) if history else (0, _GENESIS)
        appended = (sequence + 1, event_id, client_order_id, canonical, previous,
                    _digest(previous, canonical))
        if self._capture_unchanged_rows(client_order_id) != (
                orders, fills, meta, history + [appended]):
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
        checkpoint = self._db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='order_events'").fetchone()
        if checkpoint != (sequence + 1,):
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")

    def _append_event(self, client_order_id, kind, detail, occurred_at):
        canonical, event_id = _canonical_event(client_order_id, kind, detail, occurred_at)
        tail = self._db.execute(
            "SELECT record_hash FROM order_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous = tail[0] if tail else _GENESIS
        self._db.execute(
            "INSERT INTO order_events(event_id,client_order_id,canonical,"
            "previous_hash,record_hash) VALUES(?,?,?,?,?)",
            (event_id, client_order_id, canonical, previous,
             _digest(previous, canonical)))

    def _transition(self, view, target, now, *, kind, detail,
                    broker_order_id=None, terminal_reason=None, filled=None,
                    set_broker=False, set_reason=False):
        if target not in _TRANSITIONS[view.status]:
            raise ValueError("INVALID_TRANSITION")
        if now < view.created_at:
            raise ValueError("INVALID_TIMESTAMP")
        fields, values = ["status=?", "updated_at=?"], [target, _iso(now)]
        if set_broker:
            fields.append("broker_order_id=?")
            values.append(broker_order_id)
        if set_reason:
            fields.append("terminal_reason=?")
            values.append(terminal_reason)
        if filled is not None:
            fields.append("filled=?")
            values.append(filled)
        values.append(view.client_order_id)
        self._db.execute(
            f"UPDATE orders SET {', '.join(fields)} WHERE client_order_id=?",
            tuple(values))
        self._append_event(view.client_order_id, kind, detail, now)
        return self._order_row(view.client_order_id)

    # ---- mutations -----------------------------------------------------

    def create(self, client_order_id, *, symbol, side, qty, limit_price,
               stop_price=None, time_in_force="DAY", now, mode="paper"):
        """Insert a CREATED paper order record; never a venue instruction."""
        if (not isinstance(client_order_id, str)
                or not _ORDER_ID.fullmatch(client_order_id)):
            raise ValueError("INVALID_ORDER_ID")
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or side not in _SIDES or not _shares(qty)
                or time_in_force not in _TIF or not _money(limit_price)
                or (stop_price is not None and not _money(stop_price))
                or (side == "BUY" and stop_price is not None
                    and stop_price >= limit_price)):
            raise ValueError("INVALID_ORDER")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        if mode != "paper":
            raise ValueError("REAL_TRADING_DISABLED")
        with self._write():
            return self._create_locked(
                client_order_id, symbol=symbol, side=side, qty=qty,
                limit_price=limit_price, stop_price=stop_price,
                time_in_force=time_in_force, now=now, mode=mode)

    def _create_locked(self, client_order_id, *, symbol, side, qty, limit_price,
                       stop_price=None, time_in_force="DAY", now, mode="paper"):
        """Checked provisional CREATED record; no commit or dispatch."""
        if not self._db.in_transaction:
            raise RuntimeError("LEDGER_TRANSACTION_REQUIRED")
        if (not isinstance(client_order_id, str)
                or not _ORDER_ID.fullmatch(client_order_id)):
            raise ValueError("INVALID_ORDER_ID")
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or side not in _SIDES or not _shares(qty)
                or time_in_force not in _TIF or not _money(limit_price)
                or (stop_price is not None and not _money(stop_price))
                or (side == "BUY" and stop_price is not None
                    and stop_price >= limit_price)):
            raise ValueError("INVALID_ORDER")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        if mode != "paper":
            raise ValueError("REAL_TRADING_DISABLED")
        self._verify()
        row = self._db.execute(
            "SELECT symbol,side,qty,order_type,limit_price,stop_price,"
            "time_in_force FROM orders WHERE client_order_id=?",
            (client_order_id,)).fetchone()
        if row is not None:
            existing = (row[0], row[1], row[2], row[3], _decimal(row[4]),
                        _decimal(row[5]) if row[5] is not None else None, row[6])
            if existing == (symbol, side, qty, "LIMIT", limit_price,
                            stop_price, time_in_force):
                return self._order_row(client_order_id)
            raise ValueError("CONFLICTING_ORDER_ID")
        before = self._capture_unchanged_rows(client_order_id)
        self._db.execute(
            "INSERT INTO orders(client_order_id,symbol,side,qty,order_type,"
            "limit_price,stop_price,time_in_force,status,session_id,mode,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (client_order_id, symbol, side, qty, "LIMIT", str(limit_price),
             str(stop_price) if stop_price is not None else None,
             time_in_force, "CREATED", self._session, "paper",
             _iso(now), _iso(now)))
        detail = {
            "symbol": symbol, "side": side, "qty": qty,
            "limit_price": str(limit_price),
            "stop_price": str(stop_price) if stop_price is not None else None,
            "time_in_force": time_in_force,
            "receipt_version": 2, "originating_session": self._session}
        self._append_event(client_order_id, "CREATED", detail, now)
        actual = self._order_row(client_order_id)
        stamp = now.astimezone(timezone.utc)
        expected = OrderView(client_order_id, symbol, side, qty, "LIMIT",
                             limit_price, stop_price, time_in_force, "CREATED",
                             0, None, None, self._session, "paper", stamp, stamp)
        if actual != expected:
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
        self._verify_unchanged_rows(client_order_id, before, "CREATED", detail, now)
        self._verify()
        return actual

    def mark_sent(self, client_order_id, *, now, require_dispatch_slot=False):
        """Assert handoff; manager claims an exclusive unresolved dispatch slot.

        The strict path never reclaims SENT, including the same intent.
        Check and transition under one SQLite write transaction so a second
        manager cannot acquire the slot from a cached CLEAN certificate.
        """
        # Preserve public input validation before acquiring the writer.
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        if type(require_dispatch_slot) is not bool:
            raise ValueError("INVALID_CONFIRMATION")
        with self._write():
            return self._mark_sent_locked(
                client_order_id, now=now, require_dispatch_slot=require_dispatch_slot)

    def _mark_sent_locked(self, client_order_id, *, now, require_dispatch_slot=False):
        """Provisional SENT claim; caller owns rollback and dispatch authority.

        This operation neither commits nor contacts a venue. Shared owners
        must call it through their registered ledger apply operation.
        """
        if not self._db.in_transaction:
            raise RuntimeError("LEDGER_TRANSACTION_REQUIRED")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        if type(require_dispatch_slot) is not bool:
            raise ValueError("INVALID_CONFIRMATION")
        self._verify()
        view = self._order_row(client_order_id)
        if require_dispatch_slot:
            if self._db.execute(
                    "SELECT 1 FROM orders WHERE status='SENT' LIMIT 1"
            ).fetchone():
                raise ValueError("UNRESOLVED_DISPATCH")
            if view.status != "CREATED":
                raise ValueError("DISPATCH_STATE_CHANGED")
        if view.status == "SENT":
            return view
        before = self._capture_unchanged_rows(client_order_id)
        actual = self._transition(view, "SENT", now, kind="SENT", detail={})
        expected = replace(view, status="SENT", updated_at=now.astimezone(timezone.utc))
        if actual != expected:
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
        self._verify_unchanged_rows(client_order_id, before, "SENT", {}, now)
        self._verify()
        return actual

    def mark_acked(self, client_order_id, broker_order_id, *, now):
        """Record a caller-asserted venue acknowledgment and its order id."""
        if (not isinstance(broker_order_id, str)
                or not _ID.fullmatch(broker_order_id)):
            raise ValueError("INVALID_BROKER_ORDER_ID")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        with self._write():
            self._verify()
            view = self._order_row(client_order_id)
            if view.broker_order_id is not None:
                # A positive ACK can arrive again after another recovery
                # owner has advanced this order. Never regress its state,
                # invent an ACK from a local terminal state, or append a
                # second ACK event. Require the durable original receipt.
                if view.broker_order_id != broker_order_id:
                    raise ValueError("CONFLICTING_BROKER_ACK")
                receipts = [
                    event["detail"]
                    for (canonical,) in self._db.execute(
                        "SELECT canonical FROM order_events "
                        "WHERE client_order_id=? ORDER BY sequence",
                        (client_order_id,))
                    for event in (json.loads(canonical),)
                    if event["kind"] == "ACKED"
                ]
                if receipts != [{"broker_order_id": broker_order_id}]:
                    raise LedgerIntegrityError("ACK_RECEIPT_DIVERGENCE")
                return view
            return self._transition(
                view, "ACKED", now, kind="ACKED",
                detail={"broker_order_id": broker_order_id},
                broker_order_id=broker_order_id, set_broker=True)

    def record_fill(self, client_order_id, fill_id, qty, price, *,
                    fee=D(0), occurred_at, now):
        """Record a caller-asserted fill; price must respect the side's limit."""
        with self._write():
            return self._record_fill_locked(
                client_order_id, fill_id, qty, price, fee=fee,
                occurred_at=occurred_at, now=now)

    def _record_fill_locked(self, client_order_id, fill_id, qty, price, *,
                            fee=D(0), occurred_at, now):
        """Provisional fill; caller owns rollback and financial authorization."""
        if not self._db.in_transaction:
            raise RuntimeError("LEDGER_TRANSACTION_REQUIRED")
        if (not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                or not _shares(qty) or not _money(price)
                or not _money(fee, positive=False)):
            raise ValueError("INVALID_FILL")
        if not (_aware(occurred_at) and _aware(now)):
            raise ValueError("INVALID_TIMESTAMP")
        self._verify()
        view = self._order_row(client_order_id)
        existing = self._db.execute(
            "SELECT client_order_id,qty,price,fee,occurred_at "
            "FROM order_fills WHERE fill_id=?", (fill_id,)).fetchone()
        if existing is not None:
            same = (existing[0] == client_order_id and existing[1] == qty
                    and _decimal(existing[2]) == price
                    and _decimal(existing[3]) == fee
                    and _parse_dt(existing[4])
                        == occurred_at.astimezone(timezone.utc))
            if not same:
                raise ValueError("CONFLICTING_FILL_ID")
            return self._order_row(client_order_id)
        # A new fill's receipt becomes the materialized order update time.
        # Do not persist a state that the ledger cannot verify on restart.
        # Venue occurrence time and exact replay have separate semantics.
        if now < view.created_at:
            raise ValueError("INVALID_TIMESTAMP")
        if view.status not in _FILLABLE:
            raise ValueError("INVALID_TRANSITION")
        if (view.filled + qty > view.qty
                or (view.side == "BUY" and price > view.limit_price)
                or (view.side == "SELL" and price < view.limit_price)):
            raise ValueError("FILL_EXCEEDS_LIMITS")
        before = self._capture_unchanged_rows(client_order_id)
        expected_fill = (fill_id, client_order_id, qty, str(price), str(fee),
                         _iso(occurred_at))
        written = self._db.execute(
            "INSERT INTO order_fills(fill_id,client_order_id,qty,price,fee,"
            "occurred_at) VALUES(?,?,?,?,?,?)", expected_fill)
        if written.rowcount != 1:
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
        detail = {"fill_id": fill_id, "qty": qty, "price": str(price),
                  "fee": str(fee), "occurred_at": _iso(occurred_at)}
        filled = view.filled + qty
        if filled == view.qty:
            actual = self._transition(view, "FILLED", now, kind="FILL",
                                      detail=detail, filled=filled)
        elif view.status == "CANCEL_PENDING":
            # A partial fill racing an in-flight cancel stays pending.
            written = self._db.execute(
                "UPDATE orders SET filled=?,updated_at=? "
                "WHERE client_order_id=?", (filled, _iso(now), client_order_id))
            if written.rowcount != 1:
                raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
            self._append_event(client_order_id, "FILL", detail, now)
            actual = self._order_row(client_order_id)
        else:
            actual = self._transition(view, "PARTIALLY_FILLED", now, kind="FILL",
                                      detail=detail, filled=filled)
        target = ("FILLED" if filled == view.qty else
                  "CANCEL_PENDING" if view.status == "CANCEL_PENDING" else
                  "PARTIALLY_FILLED")
        expected = replace(view, status=target, filled=filled,
                           updated_at=now.astimezone(timezone.utc))
        if actual != expected:
            raise LedgerIntegrityError("LEDGER_WRITE_MISMATCH")
        orders, fills, meta, history = before
        expected_fills = sorted(fills + [expected_fill], key=lambda row: row[0])
        self._verify_unchanged_rows(client_order_id,
                                    (orders, expected_fills, meta, history),
                                    "FILL", detail, now)
        self._verify()
        return actual

    def request_cancel(self, client_order_id, *, now, require_created=False):
        """Cancel locally or request venue cancellation under the write lock.

        A manager acting on a previously observed CREATED order may require
        that state to still hold. A raced dispatch must not silently turn
        local cancellation into a venue cancellation request.
        """
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        if type(require_created) is not bool:
            raise ValueError("INVALID_CANCEL_PRECONDITION")
        with self._write():
            self._verify()
            view = self._order_row(client_order_id)
            if require_created and view.status != "CREATED":
                raise ValueError("CANCEL_STATE_CHANGED")
            if view.status in ("CANCEL_PENDING", "CANCELLED"):
                return view
            if view.status == "CREATED":
                return self._transition(view, "CANCELLED", now, kind="CANCELLED",
                                        detail={"venue": "local"})
            return self._transition(view, "CANCEL_PENDING", now,
                                    kind="CANCEL_REQUESTED", detail={})

    def mark_cancelled(self, client_order_id, *, now, confirmed_absent=False):
        """Terminal cancellation; from SENT requires reconcile-confirmed absence."""
        if type(confirmed_absent) is not bool:
            raise ValueError("INVALID_CONFIRMATION")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        with self._write():
            self._verify()
            view = self._order_row(client_order_id)
            if view.status == "CANCELLED":
                return view
            if view.status == "SENT" and not confirmed_absent:
                raise ValueError("UNCONFIRMED_LOST_ACK")
            return self._transition(
                view, "CANCELLED", now, kind="CANCELLED",
                detail={"confirmed_absent": confirmed_absent})

    def mark_rejected(self, client_order_id, reason, *, now,
                      require_created=False, expected_sent=None):
        """Terminal rejection; local vetoes require an unsent order.

        An immediate dispatch refusal may bind its exact SENT observation.
        This does not authenticate a refusal or establish cross-store atomicity.
        """
        if (type(require_created) is not bool
                or (expected_sent is not None
                    and (require_created or not isinstance(expected_sent, OrderView)
                         or expected_sent.status != "SENT"
                         or expected_sent.broker_order_id is not None
                         or expected_sent.filled != 0))):
            raise ValueError("INVALID_CONFIRMATION")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 256:
            raise ValueError("INVALID_REASON")
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        with self._write():
            self._verify()
            view = self._order_row(client_order_id)
            if require_created and view.status != "CREATED":
                raise ValueError("REJECT_STATE_CHANGED")
            if expected_sent is not None and view != expected_sent:
                raise ValueError("REJECT_STATE_CHANGED")
            if view.status == "REJECTED":
                if view.terminal_reason != reason:
                    raise ValueError("CONFLICTING_TERMINAL_REASON")
                return view
            detail = {"reason": reason}
            if require_created:
                detail["local_created_veto"] = True
            return self._transition(view, "REJECTED", now, kind="REJECTED",
                                    detail=detail,
                                    terminal_reason=reason, set_reason=True)

    def mark_expired(self, client_order_id, *, now):
        """Terminal session expiry for orders that reached the venue."""
        if not _aware(now):
            raise ValueError("INVALID_TIMESTAMP")
        with self._write():
            self._verify()
            view = self._order_row(client_order_id)
            if view.status == "EXPIRED":
                return view
            return self._transition(view, "EXPIRED", now, kind="EXPIRED", detail={})

    # ---- queries ---------------------------------------------------------

    def get(self, client_order_id):
        return self._select_one(client_order_id)

    def orders(self):
        return self._select(None)

    def local_rejection_receipt(self, client_order_id):
        """Return a proven CREATED-only local BUY rejection, never a venue veto.

        Read the validated event chain and immutable order in one snapshot.
        Old/unmarked rejections and any prior SENT are deliberately excluded.
        """
        self._db.execute("BEGIN")
        try:
            self._verify()
            view = self._order_row(client_order_id)
            events = [json.loads(row[0]) for row in self._db.execute(
                "SELECT canonical FROM order_events WHERE client_order_id=? "
                "ORDER BY sequence", (client_order_id,))]
            receipt = None
            if (view.side == "BUY" and view.status == "REJECTED"
                    and view.filled == 0 and view.broker_order_id is None
                    and len(events) == 2
                    and [event["kind"] for event in events] == ["CREATED", "REJECTED"]
                    and events[1]["detail"].get("local_created_veto") is True):
                created = {
                    "symbol": view.symbol, "side": view.side, "qty": view.qty,
                    "limit_price": str(view.limit_price),
                    "stop_price": str(view.stop_price) if view.stop_price is not None else None,
                    "time_in_force": view.time_in_force,
                }
                if (not _created_detail_matches(
                            events[0]["detail"], created, view.session_id)
                        or events[1]["detail"].get("reason") != view.terminal_reason
                        or events[0]["occurred_at"] != _iso(view.created_at)
                        or events[1]["occurred_at"] != _iso(view.updated_at)):
                    raise LedgerIntegrityError("LOCAL_REJECTION_DIVERGENCE")
                receipt = view
            self._db.execute("COMMIT")
            return receipt
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def local_cancellation_receipt(self, client_order_id):
        """Return a proven never-dispatched local BUY cancellation.

        Read the validated event chain and immutable order in one snapshot.
        Venue absence and any prior SENT are deliberately excluded.
        """
        self._db.execute("BEGIN")
        try:
            self._verify()
            view = self._order_row(client_order_id)
            events = [json.loads(row[0]) for row in self._db.execute(
                "SELECT canonical FROM order_events WHERE client_order_id=? "
                "ORDER BY sequence", (client_order_id,))]
            receipt = None
            if (view.side == "BUY" and view.status == "CANCELLED"
                    and view.filled == 0 and view.broker_order_id is None
                    and len(events) == 2
                    and [event["kind"] for event in events] == ["CREATED", "CANCELLED"]
                    and events[1]["detail"] == {"venue": "local"}):
                created = {
                    "symbol": view.symbol, "side": view.side, "qty": view.qty,
                    "limit_price": str(view.limit_price),
                    "stop_price": str(view.stop_price) if view.stop_price is not None else None,
                    "time_in_force": view.time_in_force,
                }
                if (not _created_detail_matches(
                            events[0]["detail"], created, view.session_id)
                        or view.terminal_reason is not None
                        or events[0]["occurred_at"] != _iso(view.created_at)
                        or events[1]["occurred_at"] != _iso(view.updated_at)):
                    raise LedgerIntegrityError("LOCAL_CANCEL_DIVERGENCE")
                receipt = view
            self._db.execute("COMMIT")
            return receipt
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def open_orders(self):
        return self._select(_OPEN)

    def pending_reconcile(self):
        """Orders with unresolved venue state: sent-but-unacked, cancel pending."""
        return self._select(frozenset({"SENT", "CANCEL_PENDING"}))

    def _select_one(self, client_order_id):
        self._db.execute("BEGIN")
        try:
            self._verify()
            row = self._db.execute(
                "SELECT client_order_id FROM orders WHERE client_order_id=?",
                (client_order_id,)).fetchone()
            view = self._order_row(client_order_id) if row else None
            self._db.execute("COMMIT")
            return view
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _select(self, statuses):
        self._db.execute("BEGIN")
        try:
            self._verify()
            rows = self._db.execute(
                "SELECT client_order_id,symbol,side,qty,order_type,limit_price,"
                "stop_price,time_in_force,status,filled,broker_order_id,"
                "terminal_reason,session_id,mode,created_at,updated_at "
                "FROM orders ORDER BY created_at, client_order_id").fetchall()
            views = tuple(v for v in (self._row_view(r) for r in rows)
                          if statuses is None or v.status in statuses)
            self._db.execute("COMMIT")
            return views
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def fills(self, client_order_id):
        self._db.execute("BEGIN")
        try:
            self._verify()
            rows = self._db.execute(
                "SELECT fill_id,client_order_id,qty,price,fee,occurred_at "
                "FROM order_fills WHERE client_order_id=? "
                "ORDER BY occurred_at, fill_id", (client_order_id,)).fetchall()
            views = tuple(self._fill_view(r) for r in rows)
            self._db.execute("COMMIT")
            return views
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
