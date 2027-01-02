"""Restricted full-fill posting cursor, not admission or recovery authority.

Only a fresh common store, one observed unposted full fill, and the existing
restricted BUY/SELL accounting helpers are supported. No automatic replay,
migration, partial/interleaved fills, authenticated history or broker access.
"""
from types import MethodType
import re
import hashlib
import json

from ._exact_valuation import UNIT, as_decimal, cash_scaled, scaled
from ._financial_connection_policy import verify_financial_connection
from ._financial_transaction import FinancialTransactionError
from ._local_fill_evidence import (
    _read_lifecycle_full_fill_locked, _require_posted_full_fill_concordance_locked,
)
from ._local_full_buy import (
    _apply_local_full_buy_locked, _has_local_settlement_scope, _local_settlement_scope,
)
from ._local_full_sell import _apply_local_full_sell_locked
from ._scoped_financial_transaction import (
    _ScopedFinancialWrite, _scoped_financial_write,
)
from .broker._local_venue_lifecycle import _LocalVenueLifecycle, _full_fill_digest
from .orders import OrderLedger, _parse_dt
from .risk import INITIAL_EQUITY
from .reservations import (
    OfflineReservations, _BookReplay, _decimal, _integer_shares, _SYMBOL,
)

_TABLE = "local_settlement_cursor_v1"
_JOURNAL = "local_settlement_journal_v1"
_JOURNAL_GENESIS = "0" * 64


def _require(ok):
    if not ok:
        raise FinancialTransactionError("LOCAL_SETTLEMENT_CURSOR_MISMATCH")


# Persisted receipt instants use ISO calendar dates, explicit whole-minute
# offsets and at most six fractional second digits. fromisoformat alone
# silently truncates excess fractional digits and normalizes some offsets.
_RECEIPT_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _receipt_instant(value):
    """Reject lossy timestamp encodings before comparing receipt instants."""
    _require(type(value) is str and _RECEIPT_INSTANT.fullmatch(value) is not None)
    return _parse_dt(value)


def _install_local_settlement_cursor(db):
    """Genesis only; never infer cursor progress from existing financial rows."""
    _require(db.in_transaction and not db.execute(
        "SELECT 1 FROM main.local_venue_lifecycle_v1 LIMIT 1").fetchone()
        and not db.execute("SELECT 1 FROM main.order_fills LIMIT 1").fetchone()
        and not db.execute("SELECT 1 FROM main.hypothetical_fills LIMIT 1").fetchone()
        and not db.execute("SELECT 1 FROM main.hypothetical_sells LIMIT 1").fetchone())
    db.execute("""CREATE TABLE local_settlement_cursor_v1 (
        sequence INTEGER PRIMARY KEY REFERENCES local_venue_lifecycle_v1(sequence),
        event_id TEXT NOT NULL UNIQUE,
        fill_id TEXT NOT NULL UNIQUE REFERENCES local_venue_fill_v1(fill_id),
        fill_digest TEXT NOT NULL CHECK(length(fill_digest)=64),
        session_id TEXT NOT NULL,
        policy_revision TEXT NOT NULL
    )""")
    # Fresh genesis only. Existing catalogs are deliberately not upgraded
    # from unpinned source history; the owner must reject legacy catalogs.
    db.execute("""CREATE TABLE local_settlement_journal_v1 (
        sequence INTEGER PRIMARY KEY REFERENCES local_venue_lifecycle_v1(sequence),
        event_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK(kind IN ('ACCEPTED','FILLED','CANCELLED','EXPIRED')),
        origin_session TEXT NOT NULL,
        origin_policy TEXT NOT NULL,
        settlement_session TEXT,
        settlement_policy TEXT,
        effect_id TEXT UNIQUE REFERENCES local_venue_fill_v1(fill_id),
        previous_digest TEXT NOT NULL CHECK(length(previous_digest)=64),
        digest TEXT NOT NULL CHECK(length(digest)=64),
        CHECK ((kind='FILLED' AND settlement_session IS NOT NULL
                AND settlement_policy IS NOT NULL AND effect_id IS NOT NULL)
            OR (kind!='FILLED' AND settlement_session IS NULL
                AND settlement_policy IS NULL AND effect_id IS NULL))
    )""")


class _SettlementCursor:
    def __init__(self, db):
        self._db = db

    def snapshot(self):
        return tuple(self._db.execute(
            "SELECT sequence,event_id,fill_id,fill_digest,session_id,policy_revision "
            "FROM main.local_settlement_cursor_v1 ORDER BY sequence"))

    def _append_locked(self, row):
        _require(self._db.in_transaction)
        self._db.execute(
            "INSERT INTO main.local_settlement_cursor_v1 VALUES (?,?,?,?,?,?)", row)


    def _journal_snapshot(self):
        return tuple(self._db.execute(
            "SELECT * FROM main.local_settlement_journal_v1 ORDER BY sequence"))

    def _append_journal_locked(self, previous, successor):
        _require(self._db.in_transaction and self._journal_snapshot() == previous
                 and successor[:len(previous)] == previous
                 and len(successor) > len(previous))
        self._db.executemany(
            "INSERT INTO main.local_settlement_journal_v1 VALUES (?,?,?,?,?,?,?,?,?,?)",
            successor[len(previous):])
        _require(self._journal_snapshot() == successor)


def _journal_projection(venue, posted):
    """Bind every lifecycle event through the last posted economic effect.

    This fresh-store V1 journal is covered by the common owner's exact-state
    commitment. The hash chain alone is not external authentication. A later
    unposted lifecycle suffix is not financial settlement evidence. Origin
    and settlement are distinct fields, but only equal-session/policy full
    fills are admitted in this version. Never infer missing legacy rows.
    """
    orders, _, events = venue.snapshot()
    by_order = {row[0]: row for row in orders}
    by_effect = {row[0]: row for row in posted}
    _require(len(by_order) == len(orders) and len(by_effect) == len(posted)
             and all(type(e[0]) is int and e[0] == i
                     for i, e in enumerate(events, 1)))
    end = posted[-1][0] if posted else 0
    _require(type(end) is int and 0 <= end <= len(events))
    rows, accepted, terminated, seen = [], {}, set(), set()
    prior = _JOURNAL_GENESIS
    for event in events[:end]:
        sequence, event_id, broker, kind, at, effect, receipt_digest = event
        order = by_order.get(broker)
        _require(order is not None and broker not in terminated
                 and type(event_id) is str and event_id not in seen)
        seen.add(event_id)
        instant = _receipt_instant(at)
        settlement_session = settlement_policy = None
        origin_session, origin_policy = order[2:4]
        if kind == "ACCEPTED":
            _require(broker not in accepted and broker == f"paper-{sequence:08d}"
                     and effect is None and receipt_digest is None)
            accepted[broker] = instant
        else:
            # The venue writer requires terminal time >= its own acceptance.
            # Recheck that semantic invariant during replay, including
            # non-fill terminals. Sequence remains the global ordering source.
            _require(broker in accepted and instant >= accepted[broker]
                     and kind in ("FILLED", "CANCELLED", "EXPIRED"))
            terminated.add(broker)
            if kind == "FILLED":
                row = by_effect.get(sequence)
                _require(row is not None and row[:4] ==
                         (sequence, event_id, effect, receipt_digest)
                         and row[4:] == (origin_session, origin_policy))
                settlement_session, settlement_policy = row[4:]
            else:
                _require(effect is None and receipt_digest is None)
        fields = (sequence, event_id, kind, origin_session, origin_policy,
                  settlement_session, settlement_policy, effect, prior)
        payload = json.dumps((fields, order, event), ensure_ascii=True,
                             separators=(",", ":")).encode("ascii")
        # V1 domain separator is exactly one NUL byte, not literal backslash-zero.
        digest = hashlib.sha256(b"alphora-settlement-journal-v1\x00" + payload).hexdigest()
        rows.append(fields + (digest,))
        prior = digest
    _require(tuple(row[0] for row in rows if row[2] == "FILLED") ==
             tuple(row[0] for row in posted))
    return tuple(rows)


def _require_journal_prefix(cursor, venue, posted):
    expected = _journal_projection(venue, posted)
    _require(cursor._journal_snapshot() == expected)
    return expected


def _observed_rows(venue, session, policy):
    _, fills, events = venue.snapshot()
    _require(all(type(e[0]) is int and e[0] == i
                 for i, e in enumerate(events, 1)))
    by_id = {f[0]: f for f in fills}
    rows = []
    for e in events:
        if e[3] == "FILLED":
            f = by_id.get(e[5])
            _require(f is not None and f[1] == e[2]
                     and (f[3], f[4]) == (session, policy))
            rows.append((e[0], e[1], e[5], e[6], session, policy))
    _require(len(rows) == len(by_id) and {r[2] for r in rows} == set(by_id))
    return tuple(rows)


def _verify_settled_segment_cursor_locked(db, expected_catalog, *, ledger, venue,
                                           pins, settled_policy_revision,
                                           pinned_full_commitment):
    """Read-only V3 settled replay, never a settlement or rollover authority.

    The enclosing owner must independently authenticate the catalog, history
    pins, full commitment and venue policy token and hold the common lock.
    V3 currently forbids policy activation; the one authenticated token is
    used for every originating segment, never inferred from venue rows.
    Keep all V1 operational callers on their existing stricter path.
    """
    from ._financial_preflight import _financial_state_evidence_locked
    from ._local_fill_evidence import _read_verified_order_full_fill_locked
    from ._segment_receipt_persistence_v3 import _segment_history_locked
    from ._receipt_transition_v2 import _ReceiptV2, _digest
    from .broker._local_venue_events import _ident

    _require(db.in_transaction and type(ledger) is OrderLedger
             and type(venue) is _LocalVenueLifecycle
             and ledger._db is venue._db is db)
    _ident(settled_policy_revision)
    _digest(pinned_full_commitment)
    domains = ("full", "receipt-content-v3", "receipt-economics-v3")

    def commitments():
        return tuple(_financial_state_evidence_locked(
            db, expected_catalog, domain=d)[0] for d in domains)

    before = (pinned_full_commitment, pins["pinned_head"],
              pins["pinned_economic_head"])
    _require(commitments() == before)
    changes = db.total_changes
    history = _segment_history_locked(db, expected_catalog, pins=pins)
    orders = ledger._verify_settled_segment_rows_locked(expected_catalog, pins=pins)
    origins = {r.order: (r.scope[3], r.kind[6:].upper())
               for r in history if type(r) is _ReceiptV2
               and r.kind.startswith("admit-")}
    venue_orders, fills, events = venue.snapshot()
    _require(len(venue_orders) == len(orders) == len(fills)
             and len(events) == 2 * len(orders)
             and {r[1] for r in venue_orders} == set(orders) == set(origins)
             and len({r[0] for r in fills}) == len(fills)
             and all(type(e[0]) is int and e[0] == n
                     for n, e in enumerate(events, 1))
             and all(e[3] in ("ACCEPTED", "FILLED") for e in events))
    by_fill = {r[0]: r for r in fills}
    observed, seen = [], set()
    settled_order_ids = []
    settled_buys = {}
    for event in events:
        if event[3] != "FILLED":
            continue
        raw = by_fill.get(event[5])
        _require(raw is not None and raw[2] in orders and raw[2] not in seen)
        order = orders[raw[2]]
        origin, side = origins[raw[2]]
        _require(order.side == side and order.status == "FILLED"
                 and raw[3:5] == (origin, settled_policy_revision))
        receipt = _read_verified_order_full_fill_locked(
            db, venue, order, terminal_event_id=event[1],
            expected_session=origin, expected_policy_revision=settled_policy_revision)
        _require(receipt.fill_id == event[5] and raw[1] == event[2])
        if order.side == "BUY":
            settled_buys[order.client_order_id] = (order, receipt)
        seen.add(raw[2])
        settled_order_ids.append(raw[2])
        observed.append((event[0], event[1], event[5], event[6],
                         origin, settled_policy_revision))
    _require(seen == set(orders))
    # The guarded full-fill writer commits only the next cursor prefix.
    # A matching set of orders cannot establish that V3 receipt history
    # preserves that economic posting chronology (including across sessions).
    _require(tuple(settled_order_ids) == tuple(
        r.order for r in history if type(r) is _ReceiptV2
        and r.kind.startswith("settle-")))
    _require_settled_buy_intents_locked(db, settled_buys)
    observed = tuple(observed)
    cursor = _SettlementCursor(db)
    _require_journal_prefix(cursor, venue, observed)
    replay = _verify_posted_ids(cursor, observed, exact_v3=True)
    _require(db.in_transaction and db.total_changes == changes
             and commitments() == before)
    # The common owner still must compare replay against the guarded book
    # snapshot, checkpoint, registry and veto. No mutation is made here.
    return observed, replay


def _require_settled_buy_intents_locked(db, expected):
    """V3 settled-only intent concordance, not a guarded book snapshot.

    An authenticated commitment establishes identity of bytes, not their
    financial semantics. Reject unmatched or unsettled intents and bind
    reservation terms to the replayed order and its one full fill.
    The existing V1 posting path and all operational vetoes are unchanged.
    """
    _require(db.in_transaction)
    rows = tuple(db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
        "fees_paid,status FROM main.buy_intents"))
    _require(len(rows) == len(expected)
             and {row[0] for row in rows} == set(expected))
    for ident, symbol, qty, limit, stop, budget, filled, paid, status in rows:
        order, receipt = expected[ident]
        limit, stop, budget, paid = map(_decimal, (limit, stop, budget, paid))
        _require(all(value.is_finite() for value in (limit, stop, budget, paid))
                 and type(qty) is int and type(filled) is int
                 and (symbol, qty, limit, stop, filled, status) ==
                 (order.symbol, order.qty, order.limit_price, order.stop_price,
                  order.filled, "FILLED")
                 and filled == receipt.qty == qty
                 and 0 < stop < receipt.price <= limit
                 and 0 <= paid == receipt.fee <= budget)

        # V3 only accepts executable cent-denominated fee budgets. Reject
        # rather than normalize historical bytes; matching commitments do
        # not establish original admission-time cash or risk authority.
        try:
            cash_scaled(budget)
        except ValueError as exc:
            raise FinancialTransactionError(
                "LOCAL_SETTLEMENT_CURSOR_MISMATCH") from exc


class _ExactSegmentReplay(_BookReplay):
    """Bounded exact V3 projection; legacy posting arithmetic is unchanged.

    The original cash seed and cumulative turnover are distinct from marked
    equity. No Decimal arithmetic depends on the ambient context. Partial
    basis retirement uses exact rational half-even cents; disagreement with
    a persisted historical basis fails closed rather than rewriting it.
    This is read-only economic validation, not admission or settlement proof.
    """

    @staticmethod
    def _terms(symbol, qty, price, fee):
        _require(isinstance(symbol, str) and _SYMBOL.fullmatch(symbol)
                 and _integer_shares(qty))
        return qty * scaled(price, positive=True), scaled(fee)

    def buy(self, symbol, qty, price, fee):
        gross, fee = self._terms(symbol, qty, price, fee)
        held, cost = self.holdings.get(symbol, (0, as_decimal(0)))
        _require(_integer_shares(held + qty))
        cost = as_decimal(scaled(cost) + gross + fee)
        spent = as_decimal(scaled(self.spent_cash) + gross + fee)
        self.holdings[symbol] = (held + qty, cost)
        self.spent_cash = spent

    def sell(self, symbol, qty, price, fee, basis_retired):
        gross, fee = self._terms(symbol, qty, price, fee)
        held, cost = self.holdings.get(symbol, (0, as_decimal(0)))
        _require(0 < qty <= held and fee <= gross)
        cost = scaled(cost, positive=True)
        if qty == held:
            basis = cost
        else:
            cent = UNIT // 100
            denominator = held * cent
            rounded, remainder = divmod(cost * qty, denominator)
            if 2 * remainder > denominator or (
                    2 * remainder == denominator and rounded % 2):
                rounded += 1
            basis = rounded * cent
        _require(basis == scaled(basis_retired, positive=True)
                 and (qty == held or 0 < basis < cost))
        proceeds = gross - fee
        sold = as_decimal(scaled(self.sold_cash) + proceeds)
        realized = as_decimal(scaled(self.realized, signed=True) + proceeds - basis)
        remaining = as_decimal(cost - basis)
        if qty == held:
            del self.holdings[symbol]
        else:
            self.holdings[symbol] = (held - qty, remaining)
        self.sold_cash, self.realized = sold, realized


def _verify_posted_ids(cursor, expected, *, exact_v3=False):
    _require(cursor.snapshot() == expected)
    db = cursor._db
    ids = {r[2] for r in expected}
    # The persisted venue sequence is the ordering source for this bounded
    # full-fill cursor. A set of IDs alone cannot distinguish side swaps,
    # incorrect origin, or economically different receipt payloads.
    _require(db.in_transaction and len(ids) == len(expected))
    # Read raw receipt identities as well as joined projections. An inner
    # join must not silently drop an orphan, and a dict must not collapse a
    # duplicate. This checks the posted prefix only; the next venue fill may
    # legitimately remain unposted until the enclosing transaction settles it.
    raw_ledger = tuple(r[0] for r in db.execute("SELECT fill_id FROM main.order_fills"))
    raw_buys = tuple(r[0] for r in db.execute("SELECT id FROM main.hypothetical_fills"))
    raw_sells = tuple(r[0] for r in db.execute("SELECT id FROM main.hypothetical_sells"))
    _require(len(raw_ledger) == len(ids) and set(raw_ledger) == ids
             and len(raw_buys) + len(raw_sells) == len(ids)
             and not set(raw_buys).intersection(raw_sells)
             and set(raw_buys) | set(raw_sells) == ids)
    ledger = {r[0]: r[1:] for r in db.execute(
        "SELECT f.fill_id,f.client_order_id,o.session_id,o.symbol,o.side,"
        "f.qty,f.price,f.fee,f.occurred_at FROM main.order_fills f "
        "JOIN main.orders o ON o.client_order_id=f.client_order_id")}
    buys = {r[0]: r[1:] for r in db.execute(
        "SELECT f.id,f.intent_id,i.symbol,f.qty,f.price,f.fee "
        "FROM main.hypothetical_fills f "
        "JOIN main.buy_intents i ON i.id=f.intent_id")}
    sells = {r[0]: r[1:] for r in db.execute(
        "SELECT id,sequence,symbol,qty,price,fee,basis_retired "
        "FROM main.hypothetical_sells")}
    _require(set(ledger) == ids and not set(buys).intersection(sells)
             and set(buys) | set(sells) == ids)
    # Include the source event identity and the immutable fill digest, not a
    # new sequence reconstructed from book IDs or receipt arrival timestamps.
    source = {r[0]: r for r in db.execute(
        "SELECT * FROM main.local_venue_fill_v1")}
    events = {r[0]: r[1:] for r in db.execute(
        "SELECT sequence,event_id,kind,fill_id,fill_digest "
        "FROM main.local_venue_lifecycle_v1")}
    replay = _ExactSegmentReplay() if exact_v3 else _BookReplay()
    previous_sequence = sell_sequence = 0
    for sequence, event, fill, digest, session, policy in expected:
        _require(type(sequence) is int and sequence > previous_sequence
                 and events.get(sequence) == (event, "FILLED", fill, digest))
        previous_sequence = sequence
        row = source.get(fill)
        _require(row is not None and _full_fill_digest(row) == digest
                 and row[3:5] == (session, policy))
        _, _, client, _, _, symbol, side, qty, price, fee, occurred, _ = row
        price, fee = _decimal(price), _decimal(fee)
        actual = ledger[fill]
        _require(actual[:5] == (client, session, symbol, side, qty)
                 and tuple(map(_decimal, actual[5:7])) == (price, fee)
                 and _receipt_instant(actual[7]) == _receipt_instant(occurred))
        if side == "BUY":
            _require(fill in buys)
            entry = buys[fill]
            _require(entry[:3] == (client, symbol, qty)
                     and tuple(map(_decimal, entry[3:])) == (price, fee))
            replay.buy(symbol, qty, price, fee)
        else:
            _require(side == "SELL" and fill in sells)
            sell_sequence += 1
            entry = sells[fill]
            _require(entry[:3] == (sell_sequence, symbol, qty)
                     and tuple(map(_decimal, entry[3:5])) == (price, fee))
            replay.sell(symbol, qty, price, fee, _decimal(entry[5]))
    # This is an additional consistency check, not authority or migration.
    # The legacy snapshot and BUY-after-SELL veto remain mandatory.
    return replay


def _require_replay_matches_book(replay, snapshot):
    """Compare the ordered projection to the verified bounded book snapshot.

    This is an additional invariant, not a replacement for history authority,
    pending-obligation checks or the existing genesis cash anchor.
    """
    # Cumulative replay retains the original cash seed across sessions.
    # Marked opening equity is a separate risk anchor, never a cash seed.
    # Use the existing bounded exact domain to avoid ambient Decimal
    # rounding/traps; do not impose cent rounding on historical values.
    try:
        cash, spent, sold, seed = map(
            scaled, (snapshot.cash, replay.spent_cash, replay.sold_cash,
                     INITIAL_EQUITY))
    except ValueError as exc:
        raise FinancialTransactionError("LOCAL_SETTLEMENT_CURSOR_MISMATCH") from exc
    _require(cash + spent - sold == seed
             and snapshot.positions == tuple((sym, *replay.holdings[sym])
                                             for sym in sorted(replay.holdings))
             and snapshot.realized_pnl == replay.realized)


def _cursor_settlement_scope(book, ledger, venue, cursor):
    reads, tables = _local_settlement_scope(book, ledger, venue)
    reads["cursor"], tables["cursor"] = cursor.snapshot, (_TABLE,)
    reads["settlement_journal"], tables["settlement_journal"] = (
        cursor._journal_snapshot, (_JOURNAL,))
    return reads, tables


def _has_cursor_settlement_scope(tx, book, ledger, venue, cursor):
    actual = tx._registered_snapshots.get("cursor")
    journal = tx._registered_snapshots.get("settlement_journal")
    return (type(journal) is MethodType and journal.__self__ is cursor
            and journal.__func__ is _SettlementCursor._journal_snapshot
            and tx._tables.get("settlement_journal") == frozenset((_JOURNAL,))
            and type(actual) is MethodType
            and actual.__self__ is cursor
            and actual.__func__ is _SettlementCursor.snapshot
            and tx._tables.get("cursor") == frozenset((_TABLE,))
            and _has_local_settlement_scope(tx, book, ledger, venue))


def _post_cursor_bound_full_fill(book, ledger, venue, order_id, *,
                                 terminal_event_id, expected_session,
                                 expected_policy_revision, expected_receipt, now,
                                 **buy_evidence):
    """Commit accounting and the next full-fill cursor row together.

    Exact replay is intentionally refused; unknown COMMIT acknowledgement
    requires independent protected recovery, never blind retry. Existing
    internal posting wrappers remain available, so this is not mandatory
    runtime enforcement. Requires trusted, preverified common components.
    """
    _require(type(book) is OfflineReservations and type(ledger) is OrderLedger
             and type(venue) is _LocalVenueLifecycle
             and book._db is ledger._db is venue._db)
    db = book._db
    verify_financial_connection(db)
    cursor = _SettlementCursor(db)
    reads, tables = _cursor_settlement_scope(book, ledger, venue, cursor)
    with _scoped_financial_write(db, reads, tables) as tx:
        result = _apply_cursor_bound_full_fill_locked(
            tx, book, ledger, venue, cursor, order_id,
            terminal_event_id=terminal_event_id, expected_session=expected_session,
            expected_policy_revision=expected_policy_revision,
            expected_receipt=expected_receipt, now=now, **buy_evidence)
    return result


def _apply_cursor_bound_full_fill_locked(tx, book, ledger, venue, cursor,
                                         order_id, *, terminal_event_id,
                                         expected_session, expected_policy_revision,
                                         expected_receipt, now, **buy_evidence):
    """Provisional cursor and accounting under the existing verified owner.

    Does not acquire or commit a transaction, establish continuity, recover
    pending operations or grant admission. The caller must verify connection
    policy before opening the owner, and own finalization after commit.
    """
    _require(type(tx) is _ScopedFinancialWrite)
    tx.check(_require, type(book) is OfflineReservations
             and type(ledger) is OrderLedger and type(venue) is _LocalVenueLifecycle
             and type(cursor) is _SettlementCursor
             and book._db is ledger._db is venue._db is cursor._db is tx._guard.db
             and _has_cursor_settlement_scope(tx, book, ledger, venue, cursor))
    db = book._db
    observed = tx.check(_observed_rows, venue, expected_session,
                        expected_policy_revision)
    tx.check(_require, bool(observed))
    tx.check(_verify_posted_ids, cursor, observed[:-1])
    prior_journal = tx.check(_require_journal_prefix, cursor, venue, observed[:-1])
    successor_journal = tx.check(_journal_projection, venue, observed)
    target = observed[-1]
    receipt = tx.check(
        _read_lifecycle_full_fill_locked, db, ledger, venue, order_id,
        terminal_event_id=terminal_event_id, expected_session=expected_session,
        expected_policy_revision=expected_policy_revision)
    tx.check(_require, target[1] == terminal_event_id
             and target[2] == receipt.fill_id and receipt == expected_receipt)
    order = tx.check(ledger._order_row, order_id)
    tx.check(_require, order.status == "ACKED" and order.filled == 0)
    args = dict(terminal_event_id=terminal_event_id,
                expected_session=expected_session,
                expected_policy_revision=expected_policy_revision,
                expected_receipt=expected_receipt, now=now)
    if order.side == "BUY":
        tx.check(_require, not buy_evidence)
        result = _apply_local_full_buy_locked(tx, book, ledger, venue,
                                              order_id, **args)
    else:
        tx.check(_require, order.side == "SELL" and set(buy_evidence) ==
                 {"buy_order_id", "buy_terminal_event_id", "expected_buy_receipt"})
        result = _apply_local_full_sell_locked(tx, book, ledger, venue,
                                               order_id, **args, **buy_evidence)
    tx.apply("cursor", cursor._append_locked, target)
    tx.apply("settlement_journal", cursor._append_journal_locked,
             prior_journal, successor_journal)
    def require_concordance():
        # A later allowed component write can refresh its own snapshot.
        # Rebind to this exact observed prefix and policy/session before the
        # sole outer COMMIT, not merely when returning provisional results.
        _require(_observed_rows(venue, expected_session,
                                expected_policy_revision) == observed)
        _require(_require_journal_prefix(cursor, venue, observed) == successor_journal)
        replay = _verify_posted_ids(cursor, observed)
        _require_replay_matches_book(replay, book._snapshot())
        _require_posted_full_fill_concordance_locked(
            db, ledger, venue, expected_session=expected_session,
            expected_policy_revision=expected_policy_revision)

    tx.require_at_commit(require_concordance)
    return result
