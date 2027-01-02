"""Durable *offline* BUY reservations and bounded hypothetical SELL receipts.

No brokers, network, quotes, automated strategies or authenticated fills exist.
External reconciliation and independently verified market marks remain mandatory.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal as D, DecimalException, Inexact, ROUND_HALF_EVEN, localcontext
from pathlib import Path
import os
import re
import sqlite3
from uuid import uuid4

from ._exact_valuation import UNIT, cash_scaled, quote_scaled
from .risk import (BuyProposal, PaperAccount, RiskPolicy, DEFAULT_RISK_POLICY,
                   INITIAL_EQUITY, validate_buy, _validated_policy_snapshot)

from ._financial_transaction import _legacy_financial_write, _reject_receipt_store

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")


# Pin the version-1 definitions to the exact historical CREATE statements.
# SQLite stores these without the leading IF NOT EXISTS. Strict equality is
# intentional: an unrecognized definition requires a reviewed migration, not
# automatic acceptance of an equivalent-looking schema. Keep formatting in
# these literals stable for existing books.
_BOOK_TABLE_DDL = {
    "book_meta": """CREATE TABLE IF NOT EXISTS book_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    "buy_intents": """CREATE TABLE IF NOT EXISTS buy_intents (
                    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
                    limit_price TEXT NOT NULL, stop_price TEXT NOT NULL,
                    fee_budget TEXT NOT NULL, filled INTEGER NOT NULL DEFAULT 0,
                    fees_paid TEXT NOT NULL DEFAULT '0', status TEXT NOT NULL DEFAULT 'OPEN'
                )""",
    "hypothetical_fills": """CREATE TABLE IF NOT EXISTS hypothetical_fills (
                    id TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES buy_intents(id),
                    qty INTEGER NOT NULL CHECK(qty>0), price TEXT NOT NULL, fee TEXT NOT NULL
                )""",
    "hypothetical_sells": """CREATE TABLE IF NOT EXISTS hypothetical_sells (
                    id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE,
                    symbol TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
                    price TEXT NOT NULL, fee TEXT NOT NULL,
                    basis_retired TEXT NOT NULL
                )""",
    "reconciliation_guard": """CREATE TABLE IF NOT EXISTS reconciliation_guard (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    state TEXT NOT NULL CHECK(state IN ('CLEAR','CHECKING','FATAL')),
                    token TEXT
                )""",
}


def _money(value, *, positive=False):
    return isinstance(value, D) and value.is_finite() and (value > 0 if positive else value >= 0)


def _require_executable_cents(price, stop, fee):
    """New local admission only; never round or rewrite historical receipts."""
    for value, reason in ((price, "INEXACT_PAPER_PRICE"),
                          (stop, "INEXACT_PAPER_STOP")):
        try:
            if quote_scaled(value) % (UNIT // 100):
                raise ValueError("NONCENT_QUOTE")
        except ValueError as exc:
            raise ValueError(reason) from exc
    try:
        cash_scaled(fee)
    except ValueError as exc:
        raise ValueError("INEXACT_PAPER_FEE_BUDGET") from exc


def _integer_shares(value):
    return type(value) is int and 0 < value <= 1_000_000_000


def _decimal(value):
    try:
        return D(value)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise ValueError("BOOK_STATE_CORRUPT") from exc


class _BookReplay:
    """Economic transitions in caller-supplied settlement order.

    Reused by the legacy bounded replay. An interleaved history requires
    independently authenticated global order, identity, session provenance,
    and exact receipt coverage before calling these transitions. This class
    neither establishes that evidence nor authorizes admission or rollover.
    """

    def __init__(self):
        self.holdings = {}
        self.spent_cash = D(0)
        self.sold_cash = D(0)
        self.realized = D(0)

    def buy(self, symbol, qty, price, fee):
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or not _integer_shares(qty) or not _money(price, positive=True)
                or not _money(fee)):
            raise ValueError("BOOK_STATE_CORRUPT")
        held_qty, old_cost = self.holdings.get(symbol, (0, D(0)))
        try:
            with localcontext() as context:
                context.traps[Inexact] = True
                cost = old_cost + qty * price + fee
                spent = self.spent_cash + (qty * price + fee)
        except DecimalException as exc:
            raise ValueError("BOOK_STATE_CORRUPT") from exc
        self.holdings[symbol] = (held_qty + qty, cost)
        self.spent_cash = spent

    def sell(self, symbol, qty, price, fee, basis_retired):
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or not _integer_shares(qty)
                or not _money(price, positive=True) or not _money(fee)
                or not _money(basis_retired, positive=True)):
            raise ValueError("BOOK_STATE_CORRUPT")
        old_qty, old_cost = self.holdings.get(symbol, (0, D(0)))
        if qty > old_qty:
            raise ValueError("BOOK_STATE_CORRUPT")
        try:
            with localcontext() as context:
                context.prec = 50
                # Compare the fee to the exact gross, not a product rounded
                # by the caller's ambient Decimal context.
                context.traps[Inexact] = True
                gross = qty * price
                if fee > gross:
                    raise ValueError("BOOK_STATE_CORRUPT")
                proceeds = gross - fee
                context.traps[Inexact] = False
                expected_basis = (old_cost if qty == old_qty else
                                  (old_cost * qty / old_qty).quantize(
                                      D("0.01"), rounding=ROUND_HALF_EVEN))
                sold = self.sold_cash + proceeds
                realized = self.realized + (proceeds - expected_basis)
                remaining_cost = old_cost - expected_basis
        except DecimalException as exc:
            raise ValueError("BOOK_STATE_CORRUPT") from exc
        if (expected_basis != basis_retired or remaining_cost < 0
                or (qty != old_qty and remaining_cost <= 0)):
            raise ValueError("BOOK_STATE_CORRUPT")
        if qty == old_qty:
            del self.holdings[symbol]
        else:
            self.holdings[symbol] = (old_qty - qty, remaining_cost)
        self.sold_cash = sold
        self.realized = realized


@dataclass(frozen=True)
class PaperBookSnapshot:
    cash: D
    reserved_cash: D
    available_cash: D
    positions: tuple[tuple[str, int, D], ...]
    pending: tuple[tuple[str, str, int, D], ...]
    halted: bool
    session_id: str
    realized_pnl: D = D("0")


class OfflineReservations:
    """SQLite-transactional cash reservations and synthetic partial-fill receipts.

    This is **not** an order management system or executable broker adapter.
    It does not derive equity from current market quotes, nor support exits,
    corporate actions, costs beyond caller-budgeted fees or session rollover.
    """

    def __init__(self, path, *, session_id: str, starting_cash: D = INITIAL_EQUITY,
                 policy: RiskPolicy = DEFAULT_RISK_POLICY,
                 storage_mode: str | None = None):
        # None preserves the legacy fixture/open-or-create contract. A trusted
        # runtime must supply explicit creation or reopening intent from its
        # independent portfolio registration, never infer it from file absence.
        if storage_mode is not None and (
                type(storage_mode) is not str or storage_mode not in ("create", "reopen")):
            raise ValueError("INVALID_BOOK_STORAGE_MODE")
        if (not isinstance(path, (str, Path)) or not str(path).strip()
                or str(path).lower().startswith("file:")
                or str(path) == ":memory:" or "\x00" in str(path)
                or not isinstance(session_id, str) or not _ID.fullmatch(session_id)
                or type(starting_cash) is not D or starting_cash != INITIAL_EQUITY
                or not isinstance(policy, RiskPolicy)):
            raise ValueError("INVALID_PAPER_BOOK")
        # Own a validated copy, not a caller-owned policy object. A later
        # mutation must not loosen the persisted loss limit.
        policy = self._bind_policy(policy)
        self._bind_session(session_id)
        self._dispatch_fence_active = False
        # Only an absent SQLite path can bootstrap a new CLEAR guard. Any
        # pre-existing unversioned database is ambiguous: even a flat book
        # may have seen FATAL before this guard schema was introduced.
        # Never infer a safe prior reconciliation from empty positions.
        # Claim creation atomically instead of trusting a stale path-exists
        # observation. An interrupted claim leaves an ambiguous file; never
        # remove it or seed it as CLEAR on a later open. This assumes a trusted
        # directory (not protection against hostile inode/path replacement).
        fresh_storage = False
        if storage_mode != "reopen":
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if storage_mode == "create":
                    raise
            else:
                os.close(fd)
                fresh_storage = True
        # Do not let SQLite silently recreate a file that vanished after claim.
        self._db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=rw",
                                   uri=True, timeout=5, isolation_level=None)
        try:
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA foreign_keys=ON")
            # Do not persistently reconfigure an observed protected store.
            # The transaction writer repeats this check under its lock.
            _reject_receipt_store(self._db)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            with self._write():
                self._initialize_locked(session_id=session_id, starting_cash=starting_cash,
                                        policy=policy, storage_mode=storage_mode,
                                        fresh_storage=fresh_storage)
        except BaseException:
            self._db.close()
            raise

    def _bind_policy(self, policy):
        """Pin explicit owner-supplied policy once, never from database metadata."""
        if hasattr(self, "_policy_fingerprint"):
            raise ValueError("BOOK_POLICY_ALREADY_BOUND")
        snapshot = _validated_policy_snapshot(policy)
        fingerprint = snapshot.fingerprint()
        if not fingerprint:
            raise ValueError("INVALID_PAPER_BOOK")
        self._policy = snapshot
        self._policy_fingerprint = fingerprint
        return snapshot

    def _bind_session(self, session_id):
        # The legacy book is a single-session owner. Never learn its expected
        # identity from a mutable database row or permit warm relabeling.
        if (hasattr(self, "_session_pin") or type(session_id) is not str
                or not _ID.fullmatch(session_id)):
            raise ValueError("BOOK_SESSION_UNVERIFIED")
        self._session_pin = session_id

    def _require_session_locked(self):
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        expected = getattr(self, "_session_pin", None)
        if (type(expected) is not str or not _ID.fullmatch(expected)
                or self._db.execute(
                    "SELECT value FROM main.book_meta WHERE key='session_id'"
                ).fetchall() != [(expected,)]):
            raise ValueError("BOOK_SESSION_UNVERIFIED")
        return expected

    @classmethod
    def _from_bound_connection(cls, db, *, session_id, policy):
        """Bind to a caller-owned financial connection without opening or committing.

        The enclosing trusted owner still controls transaction scope, enrollment
        and preflight. Session and policy are explicit; no store-derived fallback.
        """
        book = cls.__new__(cls)
        book._db = db
        book._bind_policy(policy)
        book._bind_session(session_id)
        book._dispatch_fence_active = False
        return book

    def _initialize_locked(self, *, session_id, starting_cash, policy,
                           storage_mode, fresh_storage):
        """Initialize or validate under the caller's active writer; never commit."""
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        schema_version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if schema_version not in (0, 1):
            raise ValueError("BOOK_STATE_CORRUPT")
        if schema_version == 1:
            # A versioned book must already have all of its durable
            # financial tables, even when they would contain no rows.
            # Never silently repair missing evidence on reopen.
            actual = dict(self._db.execute(
                "SELECT name,sql FROM main.sqlite_master WHERE type='table'"))
            for name, ddl in _BOOK_TABLE_DDL.items():
                expected = ddl.replace("CREATE TABLE IF NOT EXISTS ",
                                       "CREATE TABLE ", 1)
                if actual.get(name) != expected:
                    raise ValueError("BOOK_STATE_CORRUPT")
        self._db.execute(_BOOK_TABLE_DDL["book_meta"])
        self._db.execute(_BOOK_TABLE_DDL["buy_intents"])
        self._db.execute(_BOOK_TABLE_DDL["hypothetical_fills"])
        self._db.execute(_BOOK_TABLE_DDL["hypothetical_sells"])
        meta = dict(self._db.execute("SELECT key,value FROM main.book_meta"))
        fresh_bootstrap = False
        if storage_mode == "create" and meta:
            # A newly claimed file must not contain another book.
            raise ValueError("BOOK_STATE_CORRUPT")
        if not meta:
            # Missing metadata in a pre-existing file could indicate
            # deletion/corruption of the prior book, not a new one.
            if not fresh_storage:
                raise ValueError("BOOK_STATE_CORRUPT")
            if (self._db.execute("SELECT 1 FROM buy_intents LIMIT 1").fetchone()
                    or self._db.execute("SELECT 1 FROM hypothetical_fills LIMIT 1").fetchone()
                    or self._db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone()):
                raise ValueError("BOOK_STATE_CORRUPT")
            self._db.executemany("INSERT INTO main.book_meta(key,value) VALUES(?,?)", [
                ("session_id", session_id), ("starting_cash", str(starting_cash)),
                ("cash", str(starting_cash)), ("halted", "0"),
                ("risk_policy", policy.fingerprint()),
            ])
            fresh_bootstrap = True
        elif (meta.get("session_id") != session_id or
              _decimal(meta.get("starting_cash", "0")) != starting_cash or
              (set(meta) != {"session_id", "starting_cash", "cash", "halted", "risk_policy"}
               or meta.get("risk_policy") != policy.fingerprint())):
            raise ValueError("BOOK_REOPEN_MISMATCH")
        # Migration of legacy single-session books. Do not silently
        # recreate a missing guard on a versioned book: losing that
        # row could otherwise erase an interrupted/FATAL observation.
        self._db.execute(_BOOK_TABLE_DDL["reconciliation_guard"])
        if schema_version == 0:
            if self._db.execute(
                    "SELECT COUNT(*) FROM main.reconciliation_guard"
            ).fetchone()[0]:
                raise ValueError("BOOK_STATE_CORRUPT")
            # Upgrade existing v0 books into durable FATAL quarantine,
            # including occupied, fully filled, cancelled, or flat
            # portfolios. Prior reconciliation safety is unknowable.
            # Accepted synthetic fills can still settle while guarded.
            state = "CLEAR" if fresh_bootstrap else "FATAL"
            self._db.execute(
                "INSERT INTO main.reconciliation_guard(id,state,token) "
                "VALUES(1,?,NULL)", (state,))
            self._db.execute("PRAGMA user_version=1")
        elif schema_version != 1:
            raise ValueError("BOOK_STATE_CORRUPT")
        # Reopening a corrupted persisted book must fail before any
        # new reservations or hypothetical fills can be recorded.
        self._guard_state()
        self._snapshot()

    @contextmanager
    def _write(self):
        with _legacy_financial_write(self._db, reject_receipt_store=True):
            yield

    def close(self):
        self._db.close()

    def _meta(self, key):
        item = self._db.execute("SELECT value FROM main.book_meta WHERE key=?", (key,)).fetchone()
        if item is None:
            raise ValueError("BOOK_STATE_CORRUPT")
        return item[0]

    def _effective_policy_locked(self):
        """Check the session-pinned policy before risk or admission work.

        Book-local consistency only, not authenticated configuration
        activation, rollback protection, or a new session owner.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        try:
            expected = getattr(self, "_policy_fingerprint", None)
            if type(expected) is not str or not expected:
                raise ValueError("BOOK_POLICY_UNVERIFIED")
            policy = _validated_policy_snapshot(getattr(self, "_policy", None))
            if (policy.fingerprint() != expected
                    or self._meta("risk_policy") != expected):
                raise ValueError("BOOK_POLICY_UNVERIFIED")
        except (ValueError, DecimalException) as exc:
            raise ValueError("BOOK_POLICY_UNVERIFIED") from exc
        return policy

    def _guard_state(self):
        rows = self._db.execute(
            "SELECT id,state,token FROM main.reconciliation_guard").fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            raise ValueError("BOOK_STATE_CORRUPT")
        _ident, state, token = rows[0]
        if (state == "CHECKING"
                and (type(token) is not str
                     or not re.fullmatch(r"(?:loss:)?[0-9a-f]{32}", token))):
            raise ValueError("BOOK_STATE_CORRUPT")
        if state not in ("CLEAR", "CHECKING", "FATAL") or (
                state != "CHECKING" and token is not None):
            raise ValueError("BOOK_STATE_CORRUPT")
        return state, token

    def reconciliation_guarded(self):
        """True for an unfinished reconciliation or a durably observed FATAL."""
        self._db.execute("BEGIN")
        try:
            guarded = self._guard_state()[0] != "CLEAR"
            self._db.execute("COMMIT")
            return guarded
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _persist_guard_in_transaction(self, *, previous_state, previous_token,
                                      state, token):
        """Verify the durable guard transition before allowing publication."""
        if not self._db.in_transaction:
            raise ValueError("GUARD_POSTCONDITION_FAILED")
        # SQLite rowcount counts the direct UPDATE, not trigger side effects.
        # Reject additional counted writes, including no-op updates. This is a
        # narrow postcondition, not a substitute for trusted schema/connection
        # admission or independent durable quarantine after a failed write.
        changes_before = self._db.total_changes
        cursor = self._db.execute(
            "UPDATE main.reconciliation_guard SET state=?,token=? "
            "WHERE id=1 AND state=? AND token IS ?",
            (state, token, previous_state, previous_token))
        if (cursor.rowcount != 1
                or self._db.total_changes - changes_before != 1
                or self._db.execute(
                "SELECT id,state,token FROM main.reconciliation_guard"
        ).fetchall() != [(1, state, token)]):
            raise ValueError("GUARD_POSTCONDITION_FAILED")

    def begin_reconciliation(self):
        """Durably guard BUY dispatch BEFORE reading potentially divergent truth.

        A crash after this commit, including after observing FATAL but before
        recording its verdict, leaves CHECKING and blocks new BUYs on reopen.
        An overlapping/replayed check cannot silently clear a prior guard.
        """
        return self._begin_guard(uuid4().hex)

    def _begin_loss_observation(self):
        """Prearm a purpose-bound local loss check, not a CLEAN certificate."""
        return self._begin_guard("loss:" + uuid4().hex)

    def _begin_guard(self, token):
        publication_error = None
        with self._write():
            self._snapshot()
            if self._guard_state()[0] != "CLEAR":
                return None
            # Preserve the writer lock across rollback of a rejected CHECKING
            # transition and a separately verified FATAL latch. Never commit
            # the rejected statement or its trigger side effects. This is
            # local containment only: death before this COMMIT, a failing
            # FATAL write, or restoration of the book still requires an
            # independently protected registry-first prearm.
            self._db.execute("SAVEPOINT guard_publication")
            try:
                self._persist_guard_in_transaction(
                    previous_state="CLEAR", previous_token=None,
                    state="CHECKING", token=token)
            except ValueError as exc:
                if str(exc) != "GUARD_POSTCONDITION_FAILED":
                    raise
                self._db.execute("ROLLBACK TO guard_publication")
                self._db.execute("RELEASE guard_publication")
                try:
                    self._persist_guard_in_transaction(
                        previous_state="CLEAR", previous_token=None,
                        state="FATAL", token=None)
                except BaseException as containment_error:
                    # The outer transaction rolls back; never claim a veto
                    # was persisted when its own verification failed.
                    exc.add_note("Local FATAL containment not verified")
                    raise exc from containment_error
                publication_error = exc
            else:
                self._db.execute("RELEASE guard_publication")
        if publication_error is not None:
            # Only report the original refusal after the FATAL transaction
            # commits. No token or CLEAN verdict escapes this path.
            raise publication_error
        return token

    def finish_reconciliation(self, token, *, fatal):
        """Latch FATAL or clear only the matching in-flight CLEAN/WARN check.

        None means this caller did not own the guard; it may never clear it.
        A purpose-bound loss token is not a reconciliation receipt. Only the
        loss observer may clear it; generic FATAL escalation with None is
        still permitted. Keeping a guard is not session recovery.
        """
        if type(fatal) is not bool or (token is not None
                and (type(token) is not str
                     or not re.fullmatch(r"[0-9a-f]{32}", token))):
            raise ValueError("INVALID_RECONCILIATION_RECEIPT")
        with self._write():
            state, existing = self._guard_state()
            if fatal:
                self._persist_guard_in_transaction(
                    previous_state=state, previous_token=existing,
                    state="FATAL", token=None)
                return True
            if token is None:
                return state != "CLEAR"
            if state != "CHECKING" or existing != token:
                raise ValueError("RECONCILIATION_GUARD_CONFLICT")
            # Do not publish a clean result for a relabeled session.
            self._require_session_locked()
            self._persist_guard_in_transaction(
                previous_state=state, previous_token=existing,
                state="CLEAR", token=None)
            return False

    def _snapshot(self):
        session_id = self._require_session_locked()
        cash = _decimal(self._meta("cash"))
        halted = self._meta("halted")
        if not _money(cash) or halted not in ("0", "1"):
            raise ValueError("BOOK_STATE_CORRUPT")
        active = []
        reserved = D(0)
        intents = {}
        for ident, symbol, qty, limit, stop, budget, filled, paid, status in self._db.execute(
            "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,fees_paid,status "
            "FROM buy_intents ORDER BY id"
        ):
            limit, stop, budget, paid = map(_decimal, (limit, stop, budget, paid))
            if (not isinstance(ident, str) or not _ID.fullmatch(ident)
                    or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                    or not _integer_shares(qty) or type(filled) is not int
                    or not 0 <= filled <= qty
                    or not _money(limit, positive=True) or not _money(stop, positive=True)
                    or stop >= limit or not _money(budget)
                    or not _money(paid) or paid > budget
                    or status not in ("OPEN", "FILLED", "CANCELLED")
                    or (status == "FILLED") != (filled == qty)
                    or (status == "OPEN" and filled == qty)):
                raise ValueError("BOOK_STATE_CORRUPT")
            intents[ident] = (symbol, qty, limit, stop, budget, filled, paid)
            if status == "OPEN":
                try:
                    with localcontext() as context:
                        context.traps[Inexact] = True
                        remaining = (qty - filled) * limit + budget - paid
                        reserved += remaining
                except DecimalException as exc:
                    raise ValueError("BOOK_STATE_CORRUPT") from exc
                active.append((ident, symbol, qty - filled, remaining))
        economics = _BookReplay()
        fill_totals = {}
        for fill_id, intent_id, qty, price, fee in self._db.execute(
            "SELECT id,intent_id,qty,price,fee FROM hypothetical_fills"
        ):
            price, fee = _decimal(price), _decimal(fee)
            if (not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                    or intent_id not in intents or not _integer_shares(qty)
                    or not _money(price, positive=True) or not _money(fee)
                    or not intents[intent_id][3] < price <= intents[intent_id][2]):
                raise ValueError("BOOK_STATE_CORRUPT")
            old_qty, old_fees = fill_totals.get(intent_id, (0, D(0)))
            symbol = intents[intent_id][0]
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    updated_fees = old_fees + fee
            except DecimalException as exc:
                raise ValueError("BOOK_STATE_CORRUPT") from exc
            economics.buy(symbol, qty, price, fee)
            fill_totals[intent_id] = (old_qty + qty, updated_fees)
        # Replay SELLs in sequence after all BUYs. New BUYs are forbidden
        # after the first SELL in this bounded phase, so chronological order
        # cannot be reordered to create synthetic short exposure.
        sell_sequence = 0
        rows = self._db.execute(
            "SELECT id,sequence,symbol,qty,price,fee,basis_retired "
            "FROM hypothetical_sells ORDER BY sequence").fetchall()
        if rows and active:
            raise ValueError("BOOK_STATE_CORRUPT")
        for sell_id, sequence, symbol, qty, price_raw, fee_raw, basis_raw in rows:
            price, fee, basis_retired = map(_decimal, (price_raw, fee_raw, basis_raw))
            if (not isinstance(sell_id, str) or not _ID.fullmatch(sell_id)
                    or type(sequence) is not int or sequence != sell_sequence + 1):
                raise ValueError("BOOK_STATE_CORRUPT")
            economics.sell(symbol, qty, price, fee, basis_retired)
            sell_sequence += 1
        try:
            with localcontext() as context:
                context.traps[Inexact] = True
                reconstructed_cash = cash + economics.spent_cash - economics.sold_cash
                available_cash = cash - reserved
        except DecimalException as exc:
            raise ValueError("BOOK_STATE_CORRUPT") from exc
        if (reserved > cash or reconstructed_cash != INITIAL_EQUITY
                or any(fill_totals.get(ident, (0, D(0))) != (row[5], row[6])
                       for ident, row in intents.items())):
            raise ValueError("BOOK_STATE_CORRUPT")
        return PaperBookSnapshot(cash, reserved, available_cash,
                                 tuple((sym, *economics.holdings[sym])
                                       for sym in sorted(economics.holdings)),
                                 tuple(active), (halted == "1" or self._guard_state()[0] != "CLEAR"),
                                 session_id,
                                 economics.realized)

    def _require_legacy_dispatch_namespace(self):
        """Narrow admission containment, not full schema/continuity proof.

        The five legacy book tables have no supported triggers and must
        retain their pinned definitions, including after a warm open.
        Independent checkpoint tables do have legitimate immutability
        triggers; this check does not attest them. Reject attached/temp
        namespaces as well. This does not establish durable quarantine if
        a failed publication leaves no persistent schema evidence.
        """
        tables = tuple(_BOOK_TABLE_DDL)
        placeholders = ",".join("?" for _ in tables)
        if ([row[1] for row in self._db.execute("PRAGMA database_list")] != ["main"]
                or self._db.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='trigger' "
                    "AND lower(tbl_name) IN (" + placeholders + ") LIMIT 1",
                    tables,
                ).fetchone() is not None):
            raise ValueError("LEGACY_DISPATCH_SCHEMA_UNVERIFIED")
        # Initialization pins these definitions, but another connection can
        # change DDL after opening the book. Recheck while the admission
        # writer excludes competing schema changes, before any venue effect.
        actual = dict(self._db.execute(
            "SELECT name,sql FROM main.sqlite_master WHERE type='table' "
            "AND name IN (" + placeholders + ")", tables))
        if any(actual.get(name) != ddl.replace(
                "CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1)
                for name, ddl in _BOOK_TABLE_DDL.items()):
            raise ValueError("LEGACY_DISPATCH_SCHEMA_UNVERIFIED")

    @contextmanager
    def local_dispatch_fence(self, *, reduce_only=False):
        """Serialize local venue admission with durable book guard writers.

        Holds the existing SQLite writer lock until the synchronous offline
        adapter returns. It is NOT an atomic commit across the book, ledger
        and in-memory venue; SENT still requires positive recovery evidence.
        No book writes or external I/O may be initiated inside this boundary.
        """
        with self._local_admission_fence(reduce_only=reduce_only):
            yield

    @contextmanager
    def _local_bulk_venue_fence(self, *, reconciliation_token=None):
        """Serialize legacy local matching/expiry with book guard publication.

        Only CLEAR or the exact ordinary startup reconciliation token permits
        a synchronous venue mutation. A loss-observation token never does.
        This is a book-local writer fence, not authenticated authority or an
        atomic transaction spanning the adapter and ledger. Settle incurred
        receipts after releasing the lock; do not call sync inside this scope.
        """
        if reconciliation_token is not None and (
                type(reconciliation_token) is not str
                or not re.fullmatch(r"[0-9a-f]{32}", reconciliation_token)):
            raise ValueError("RECONCILIATION_GUARDED")
        required = (("CLEAR", None) if reconciliation_token is None
                    else ("CHECKING", reconciliation_token))
        refusal = None
        with self._write():
            if self._guard_state() != required:
                raise ValueError("RECONCILIATION_GUARDED")
            try:
                self._require_legacy_dispatch_namespace()
            except ValueError as exc:
                if str(exc) != "LEGACY_DISPATCH_SCHEMA_UNVERIFIED":
                    raise
                if reconciliation_token is not None:
                    # Startup already has a durable CHECKING guard.
                    raise
                # Direct CLEAR calls have no prearmed guard. If the local
                # guard table itself is still the pinned trigger-free table,
                # record FATAL under this same writer before reporting refusal.
                # Do not execute DML through an unverified guard namespace.
                self._persist_legacy_schema_refusal(exc)
                refusal = exc
            else:
                self._require_session_locked()
                self._dispatch_fence_active = True
                try:
                    yield
                finally:
                    self._dispatch_fence_active = False
        if refusal is not None:
            # Report only after COMMIT. This is local containment, not an
            # independently durable prearm against crash or store rollback.
            raise refusal

    def _persist_legacy_schema_refusal(self, exc):
        # Called only after a schema refusal under the serialized CLEAR
        # writer. Never attempt DML through an unverified guard table.
        try:
            if not self._legacy_bulk_guard_writable():
                exc.add_note("Local FATAL containment not verified")
                raise exc
            self._persist_guard_in_transaction(
                previous_state="CLEAR", previous_token=None,
                state="FATAL", token=None)
        except Exception as containment_error:
            if containment_error is exc:
                raise
            exc.add_note("Local FATAL containment not verified")
            raise exc from containment_error

    def _legacy_bulk_guard_writable(self):
        if [row[1] for row in self._db.execute("PRAGMA database_list")] != ["main"]:
            return False
        expected = _BOOK_TABLE_DDL["reconciliation_guard"].replace(
            "CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1)
        return (self._db.execute(
            "SELECT sql FROM main.sqlite_master WHERE type='table' "
            "AND name='reconciliation_guard'").fetchall() == [(expected,)]
            and self._db.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='trigger' "
                "AND lower(tbl_name)='reconciliation_guard' LIMIT 1"
            ).fetchone() is None)

    @contextmanager
    def local_new_sell_intent_fence(self):
        """Fence legacy SELL ledger creation against existing book guards.

        The separate ledger remains a separate transaction. This is only
        legacy containment under the book writer, not independently durable
        quarantine or authenticated financial authority.
        """
        with self._local_admission_fence(reduce_only=True):
            yield

    @contextmanager
    def _local_admission_fence(self, *, reduce_only):
        if type(reduce_only) is not bool:
            raise ValueError("INVALID_CONFIRMATION")
        refusal = None
        with self._write():
            # Preserve the stronger persisted guard verdict, even if an
            # unexpected trigger is also present. Read the qualified guard
            # before any unqualified book snapshot or other financial work.
            if self._guard_state()[0] != "CLEAR":
                raise ValueError("RECONCILIATION_GUARDED")
            try:
                self._require_legacy_dispatch_namespace()
            except ValueError as exc:
                if str(exc) != "LEGACY_DISPATCH_SCHEMA_UNVERIFIED":
                    raise
                self._persist_legacy_schema_refusal(exc)
                refusal = exc
            else:
                self._effective_policy_locked()
                snapshot = self._snapshot()
                if snapshot.halted and not reduce_only:
                    raise ValueError("PAPER_BOOK_HALTED")
                self._dispatch_fence_active = True
                try:
                    yield
                finally:
                    self._dispatch_fence_active = False
        if refusal is not None:
            # Publish the refusal only after the local FATAL commit. This is
            # not an independent prearm or protection from database rollback.
            raise refusal

    def snapshot(self):
        # A synchronous local callback may inspect the same locked book.
        # Never begin/commit a nested transaction or release the owner's lock.
        if self._dispatch_fence_active:
            return self._snapshot()
        self._db.execute("BEGIN")
        try:
            result = self._snapshot()
            self._db.execute("COMMIT")
            return result
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _persist_halt_in_transaction(self):
        # The public snapshot also reports CHECKING/FATAL as halted. Verify
        # the actual persisted flag, including an idempotent update of 1.
        # A successful SQL return alone does not prove that a trigger did
        # not suppress or reverse this write. Failure must unwind the
        # caller's transaction; full schema admission is a separate gate.
        if not self._db.in_transaction:
            raise ValueError("HALT_POSTCONDITION_FAILED")
        cursor = self._db.execute(
            "UPDATE main.book_meta SET value='1' WHERE key='halted'")
        if (cursor.rowcount != 1 or self._db.execute(
                "SELECT value FROM main.book_meta WHERE key='halted'"
        ).fetchall() != [("1",)]):
            raise ValueError("HALT_POSTCONDITION_FAILED")

    def halt(self):
        """One-way manual pause for this session (including across restarts)."""
        with self._write():
            self._persist_halt_in_transaction()

    def observe_daily_loss(self, account: PaperAccount, *, reconciled: bool = False,
                           expected_snapshot: PaperBookSnapshot | None = None,
                           _reconciliation_token: str | None = None):
        """Persist a one-way offline halt from a caller-asserted account mark.

        This is an explicit observation operation, NOT a live monitoring feed.
        Reconciliation and mark authenticity remain the caller's responsibility.
        It must also run on idempotent reservation retries, which otherwise skip
        the pre-trade risk gate. A supplied snapshot is a bounded stale-state
        check, not a monotonic revision or cross-store reconciliation receipt.
        """
        if not isinstance(account, PaperAccount) or reconciled is not True:
            raise ValueError("INVALID_OR_UNRECONCILED_ACCOUNT")
        if (expected_snapshot is not None
                and type(expected_snapshot) is not PaperBookSnapshot):
            raise ValueError("INVALID_EXPECTED_BOOK_SNAPSHOT")
        with self._write():
            snapshot = self._snapshot()
            state, token = self._guard_state()
            # The local runner prearms CHECKING before computing the mark.
            # Only that exact owner may complete the observation and clear
            # CHECKING, atomically with any irreversible loss halt. The
            # public snapshot masks the actual terminal flag while guarded.
            if _reconciliation_token is not None:
                if (type(_reconciliation_token) is not str
                        or not re.fullmatch(r"loss:[0-9a-f]{32}", _reconciliation_token)
                        or state != "CHECKING" or token != _reconciliation_token
                        or expected_snapshot is None
                        or replace(snapshot, halted=self._meta("halted") == "1")
                        != expected_snapshot):
                    raise ValueError("STALE_RECONCILED_BOOK_SNAPSHOT")
            elif expected_snapshot is not None and (
                    snapshot != expected_snapshot or state != "CLEAR"):
                raise ValueError("STALE_RECONCILED_BOOK_SNAPSHOT")

            def complete_observation():
                if _reconciliation_token is not None:
                    self._persist_guard_in_transaction(
                        previous_state="CHECKING", previous_token=token,
                        state="CLEAR", token=None)
                return self._snapshot()

            # The public snapshot is also halted while reconciliation is
            # CHECKING/FATAL. Only an already-persisted terminal halt may
            # skip the loss observer: the guard must not swallow a real
            # breached mark that needs a permanent book_meta write.
            if self._meta("halted") == "1":
                return complete_observation()
            if (account.session_id != snapshot.session_id
                    or account.session_open_equity != INITIAL_EQUITY
                    or account.cash != snapshot.cash):
                raise ValueError("UNRECONCILED_CASH_OR_SESSION")
            if (type(account.equity) is not D or not _money(account.equity, positive=True)
                    or type(account.day_pnl) is not D or not account.day_pnl.is_finite()
                    or type(account.halted) is not bool):
                raise ValueError("INVALID_ACCOUNT_STATE")
            policy = self._effective_policy_locked()
            # Use the book's pinned effective daily-loss policy, not the
            # global 2% default. Observation must durably stop a stricter
            # session at its own inclusive boundary even with no new BUY.
            # Full session-opening-equity rollover is still unsupported (#42):
            # this book deliberately accepts only the original $100k session.
            try:
                with localcontext() as context:
                    context.prec = 80
                    context.traps[Inexact] = True
                    loss_floor = -(INITIAL_EQUITY * policy.daily_loss_fraction)
                    equity_floor = INITIAL_EQUITY + loss_floor
            except DecimalException as exc:
                raise ValueError("UNREPRESENTABLE_ACCOUNT_MARK") from exc
            # Compare absolute equity as well as caller-asserted day P&L;
            # the one-way halt is persisted inside this SQLite transaction.
            if (account.halted or account.day_pnl <= loss_floor
                    or account.equity <= equity_floor):
                self._persist_halt_in_transaction()
                return complete_observation()
            # A finite Decimal can still overflow the active arithmetic
            # context, or round a near-boundary P&L comparison. Such marks
            # are not a trustworthy reconciled snapshot: veto fail-closed.
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    day_change = account.equity - INITIAL_EQUITY
                    pnl_gap = abs(day_change - account.day_pnl)
            except DecimalException as exc:
                raise ValueError("UNREPRESENTABLE_ACCOUNT_MARK") from exc
            if account.cash > account.equity or pnl_gap > D("0.01"):
                raise ValueError("INCONSISTENT_ACCOUNT_STATE")
            return complete_observation()

    def reserve_buy(self, intent_id: str, account: PaperAccount,
                    proposal: BuyProposal, *, fee_budget: D = D(0),
                    reconciled: bool = False,
                    expected_snapshot: PaperBookSnapshot | None = None):
        """Reserve virtual cash; NEVER communicate this intent to any venue.

        When supplied, the caller's book snapshot must match both the loss
        observation and the reservation writer. This is a bounded equality
        fence, not an ABA-safe or cross-store reconciliation receipt.
        """
        if not isinstance(account, PaperAccount) or reconciled is not True:
            raise ValueError("INVALID_OR_UNRECONCILED_INTENT")
        # Preserve the established already-halted rejection contract while
        # recording new loss observations even on idempotent retries.
        if self.snapshot().halted:
            # A temporary reconciliation quarantine must still reject BUYs,
            # but must not swallow a reconciled breach on this entry path.
            # The observer skips an already-persisted terminal halt and
            # commits any new one before we raise outside its transaction.
            self.observe_daily_loss(account, reconciled=reconciled,
                                    expected_snapshot=expected_snapshot)
            raise ValueError("PAPER_BOOK_HALTED")
        observed = self.observe_daily_loss(account, reconciled=reconciled,
                                           expected_snapshot=expected_snapshot)
        if observed.halted:
            raise ValueError("RISK_VETO:DAILY_LOSS_HALT")
        # The existing reconciled observation commits before validation of a
        # new proposal. Rejecting a fee or tick must not undo that loss halt.
        if (not isinstance(intent_id, str) or not _ID.fullmatch(intent_id)
                or not isinstance(proposal, BuyProposal)):
            raise ValueError("INVALID_OR_UNRECONCILED_INTENT")
        _require_executable_cents(proposal.price, proposal.stop_price, fee_budget)
        with self._write():
            result = self._reserve_buy_locked(
                intent_id, account, proposal, fee_budget=fee_budget,
                expected_snapshot=expected_snapshot, persist_loss_halt=True)
        if result is None:
            # The public path commits a newly detected halt before rejecting.
            raise ValueError("RISK_VETO:DAILY_LOSS_HALT")
        return result

    def _reserve_buy_locked(self, intent_id, account, proposal, *,
                            fee_budget, expected_snapshot, persist_loss_halt=False):
        """Existing reservation arithmetic, without owning a transaction.

        Only the legacy public wrapper may request an in-transaction halt.
        A common owner must first durably observe loss and authenticate its
        current observation; an unexpected veto here cannot authorize entry.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if (not isinstance(account, PaperAccount)
                or not isinstance(intent_id, str) or not _ID.fullmatch(intent_id)
                or not isinstance(proposal, BuyProposal)):
            raise ValueError("INVALID_OR_UNRECONCILED_INTENT")
        _require_executable_cents(proposal.price, proposal.stop_price, fee_budget)
        snapshot = self._snapshot()
        if snapshot.halted:
            raise ValueError("PAPER_BOOK_HALTED")
        if expected_snapshot is not None and snapshot != expected_snapshot:
            raise ValueError("STALE_RECONCILED_BOOK_SNAPSHOT")
        policy = self._effective_policy_locked()
        if self._db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone():
            raise ValueError("BUY_AFTER_SELL_UNSUPPORTED")
        if (account.session_id != snapshot.session_id or
                account.session_open_equity != INITIAL_EQUITY or
                account.cash != snapshot.cash or account.halted):
            raise ValueError("UNRECONCILED_CASH_OR_SESSION")
        if not isinstance(proposal.symbol, str) or not _SYMBOL.fullmatch(proposal.symbol):
            raise ValueError("INVALID_SYMBOL")
        # New exposure (including dispatch retries) cannot use an
        # incompatible legacy OPEN hold, even when its total is cents.
        # Keep its original fields and IDs for separate reconciliation.
        try:
            cash_scaled(snapshot.cash)
            cash_scaled(snapshot.available_cash)
            for limit, stop, budget, paid in self._db.execute(
                    "SELECT limit_price,stop_price,fee_budget,fees_paid "
                    "FROM buy_intents WHERE status='OPEN'"):
                _require_executable_cents(*map(_decimal, (limit, stop, budget)))
                cash_scaled(_decimal(paid))
        except ValueError as exc:
            raise ValueError("RISK_VETO:LEGACY_EXECUTABLE_QUANTUM") from exc
        existing = self._db.execute(
            "SELECT symbol,qty,limit_price,stop_price,fee_budget,status FROM buy_intents WHERE id=?",
            (intent_id,)).fetchone()
        fields = (proposal.symbol, proposal.quantity, proposal.price,
                  proposal.stop_price, fee_budget)
        if existing is not None:
            old = (existing[0], D(existing[1]), D(existing[2]),
                   D(existing[3]), D(existing[4]))
            if old != fields:
                raise ValueError("CONFLICTING_INTENT_ID")
            # A cancelled intent must never appear to have been reserved
            # again: cancellation permanently releases its pending cash.
            # Reuse a NEW id to request any subsequent virtual exposure.
            if existing[5] == "CANCELLED":
                raise ValueError("CANCELLED_INTENT_ID")
            return self._snapshot()  # stable dedupe, no second reservation
        # Pre-canonical ENTRY keys hashed raw timezone and Decimal
        # spellings. A semantically identical OPEN reservation might
        # therefore have a different legacy ID after a restart/replay.
        # Quarantine the ambiguity INSIDE the SQLite write transaction,
        # before another cash hold can be created by concurrent callers.
        # Preserve old IDs and their ledger/venue links unchanged.
        # Cancelled/settled intents remain subject to their existing
        # lifecycle rules; this is containment, not canonical migration.
        for prior_id, prior_qty, prior_limit, prior_stop in self._db.execute(
                "SELECT id,qty,limit_price,stop_price FROM buy_intents "
                "WHERE symbol=? AND status='OPEN'", (proposal.symbol,)):
            if (prior_id != intent_id
                    and D(prior_qty) == proposal.quantity
                    and D(prior_limit) == proposal.price
                    and D(prior_stop) == proposal.stop_price):
                raise ValueError("RISK_VETO:AMBIGUOUS_LEGACY_ENTRY_INTENT")
        if (not _money(proposal.existing_instrument_value)
                or not _money(proposal.pending_included_value)
                or not _money(proposal.price, positive=True)
                or proposal.pending_included_value > proposal.existing_instrument_value):
            raise ValueError("INVALID_POSITION_VALUE")
        # Without filled positions, the offline book is entirely cash.
        # Outstanding BUYs reserve (but do not spend) that cash; they
        # cannot create investment gains. Refuse a caller-attested
        # equity increase/decrease that would invent a higher 10% cap
        # or alter the planned-loss budget. Settled SELL history cannot
        # bypass this check because new BUYs after SELLs are forbidden.
        # This is a narrow cash-only integrity invariant, NOT a trusted
        # mark receipt for a book that already holds any instruments.
        if not snapshot.positions and account.equity != snapshot.cash:
            raise ValueError("RISK_VETO:UNBACKED_ACCOUNT_EQUITY")
        # A runner proposal includes its already-counted pending exposure.
        # Direct callers may instead supply holdings only (pending=0).
        # Reconstruct the independent, marked book components under the
        # SQLite transaction. Never subtract pending from an unversioned
        # caller aggregate without independently accounting for it.
        try:
            with localcontext() as context:
                context.traps[Inexact] = True
                pending_symbol = sum(
                    (max(row[3], D(row[2]) * proposal.price)
                     for row in snapshot.pending if row[1] == proposal.symbol), D(0)
                )
                if proposal.pending_included_value > pending_symbol:
                    # Book pending orders changed or the caller presented
                    # a non-reconcilable pending witness. Require replan.
                    raise ValueError("RISK_VETO:PENDING_RECEIPT_MISMATCH")
                # Until a per-symbol, session-bound market mark is
                # authenticated and checked inside this SQLite transaction,
                # neither the caller's account equity nor the new BUY's
                # limit can certify existing holdings. Do not create any
                # NEW BUY reservation while even one position exists.
                # This is temporary containment, not an implemented
                # valuation-receipt protocol; it deliberately limits
                # further paper allocation/diversification after fills.
                if snapshot.positions:
                    raise ValueError("RISK_VETO:INSTRUMENT_MARK_RECEIPT_REQUIRED")
                # A cash-only book needs no holdings valuation. Still
                # count pending BUYs from SQLite and never accept a
                # caller's lower pending exposure as an allocation credit.
                caller_held = (proposal.existing_instrument_value -
                               proposal.pending_included_value)
                exposure = max(caller_held, D(0)) + pending_symbol
                exposure_with_fees = exposure + fee_budget
        except DecimalException as exc:
            raise ValueError("RISK_VETO:UNREPRESENTABLE_LEDGER_ARITHMETIC") from exc
        guard = validate_buy(
            replace(account, cash=snapshot.available_cash),
            # Reserve the *new* intent's fee budget against the
            # instrument cap too. Earlier pending fees and filled fees
            # are already included in exposure, but this intent's budget
            # would otherwise be omitted from the 10% limit.
            replace(proposal, existing_instrument_value=exposure_with_fees),
            expected_session_id=snapshot.session_id, mode="paper",
            policy=policy,
        )
        if not guard.permitted:
            if guard.reason != "DAILY_LOSS_HALT":
                raise ValueError(f"RISK_VETO:{guard.reason}")
            # Crossing the 2% daily-loss limit is a one-way shutdown,
            # not merely a rejection of this particular proposal.
            # Commit the halt in the same transaction as the risk check;
            # raising inside _write() would roll back the shutdown.
            if not persist_loss_halt:
                raise ValueError("DAILY_LOSS_OBSERVATION_REQUIRED")
            self._persist_halt_in_transaction()
            return None
        else:
            # A maximum synthetic fee is potential loss at the stop.
            # The pre-trade guard checks price-to-stop risk alone, so
            # including this budget prevents a fee-only risk-cap bypass.
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    loss_with_fees = ((proposal.price - proposal.stop_price) *
                                      proposal.quantity + fee_budget)
                    maximum_loss = account.equity * policy.risk_per_trade_fraction
                    reserve = proposal.quantity * proposal.price + fee_budget
            except DecimalException as exc:
                raise ValueError("RISK_VETO:UNREPRESENTABLE_LEDGER_ARITHMETIC") from exc
            if loss_with_fees > maximum_loss:
                raise ValueError("RISK_VETO:TRADE_RISK_EXCEEDED")
            if proposal.quantity != proposal.quantity.to_integral_value():
                raise ValueError("FRACTIONAL_SHARES")
            quantity = int(proposal.quantity)
            if not _integer_shares(quantity):
                raise ValueError("INVALID_QUANTITY")
            if reserve > snapshot.available_cash:
                raise ValueError("INSUFFICIENT_UNRESERVED_CASH")
            self._db.execute(
                "INSERT INTO buy_intents(id,symbol,qty,limit_price,stop_price,fee_budget) VALUES(?,?,?,?,?,?)",
                (intent_id, proposal.symbol, quantity, str(proposal.price),
                 str(proposal.stop_price), str(fee_budget)),
            )
            return self._snapshot()

    def _reserve_checked_buy_locked(self, intent_id, account, proposal, *,
                                    fee_budget, expected_snapshot):
        """Restricted provisional new/unfilled hold after loss observation.

        Exact book delta only, not proof of authenticated observation or
        dispatch permission. Caller must bind matching CREATED ledger intent
        and protected operation identity under the same financial owner.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if type(expected_snapshot) is not PaperBookSnapshot:
            raise ValueError("INVALID_EXPECTED_BOOK_SNAPSHOT")
        before = self._transaction_rows()
        changes = self._db.total_changes
        prior = next((row for row in before[1] if row[0] == intent_id), None)
        if prior is not None and (prior[6] != 0 or prior[8] != "OPEN"):
            raise ValueError("CHECKED_BUY_RESERVATION_PRECONDITION")
        result = self._reserve_buy_locked(
            intent_id, account, proposal, fee_budget=fee_budget,
            expected_snapshot=expected_snapshot)
        if prior is None:
            row = (intent_id, proposal.symbol, int(proposal.quantity),
                   str(proposal.price), str(proposal.stop_price), str(fee_budget),
                   0, "0", "OPEN")
            intents = tuple(sorted((*before[1], row), key=lambda item: item[0]))
            expected, count = (before[0], intents) + before[2:], 1
        else:
            expected, count = before, 0
        if (self._db.total_changes - changes != count
                or self._raw_transaction_rows() != expected):
            raise ValueError("BUY_RESERVATION_WRITE_MISMATCH")
        return result

    def _transaction_rows(self):
        """Read-only exact book state; does not mutate or clear quarantine."""
        self._snapshot()
        self._guard_state()
        return self._raw_transaction_rows()

    def _raw_transaction_rows(self):
        """Capture raw evidence even if accounting reconstruction fails."""
        return (
            tuple(self._db.execute("SELECT * FROM main.book_meta ORDER BY key")),
            tuple(self._db.execute("SELECT * FROM buy_intents ORDER BY id")),
            tuple(self._db.execute("SELECT * FROM hypothetical_fills ORDER BY id")),
            tuple(self._db.execute("SELECT * FROM hypothetical_sells ORDER BY sequence")),
            tuple(self._db.execute("SELECT * FROM main.reconciliation_guard ORDER BY id")),
            self._db.execute("PRAGMA user_version").fetchone(),
        )

    def record_hypothetical_fill(self, intent_id: str, fill_id: str,
                                 qty: int, price: D, *, fee: D = D(0),
                                 expected_order=None, verified_batch=None):
        """Record an *invented offline simulation fill*, not a broker event.

        With a verified_batch, the caller supplies the complete asserted
        ledger/venue receipt set (including the anchor receipt). Existing
        book receipts must be a matching subset, not necessarily equal:
        ledger-ahead recovery is allowed. Check the subset and settle the
        entire batch under one book writer. No cross-store authentication
        or bypass of the existing halt and financial vetoes is implied.
        """
        with self._write():
            if verified_batch is None:
                return self._record_buy_fill_locked(
                    intent_id, fill_id, qty, price, fee=fee,
                    expected_order=expected_order)
            error = "TERMINAL_BUY_RESERVATION_DIVERGENCE"
            if (expected_order is None or type(verified_batch) is not tuple
                    or not verified_batch
                    or (fill_id, qty, price, fee) not in verified_batch):
                raise ValueError(error)
            self._snapshot()
            identity = self._db.execute(
                "SELECT symbol,qty,limit_price,stop_price FROM main.buy_intents "
                "WHERE id=?", (intent_id,)).fetchone()
            if (identity is None or
                    (identity[0], identity[1], _decimal(identity[2]),
                     _decimal(identity[3])) != expected_order):
                raise ValueError(error)
            accepted = {}
            for rid, count, amount, cost in verified_batch:
                if (not isinstance(rid, str) or not _ID.fullmatch(rid)
                        or rid in accepted or not _integer_shares(count)
                        or not _money(amount, positive=True) or not _money(cost)):
                    raise ValueError(error)
                accepted[rid] = (count, amount, cost)
            if sum(row[0] for row in accepted.values()) > identity[1]:
                raise ValueError(error)
            actual = self._db.execute(
                "SELECT id,qty,price,fee FROM main.hypothetical_fills "
                "WHERE intent_id=?", (intent_id,)).fetchall()
            for rid, count, amount, cost in actual:
                if accepted.get(rid) != (count, _decimal(amount), _decimal(cost)):
                    raise ValueError(error)
            for rid, count, amount, cost in verified_batch:
                self._record_buy_fill_locked(
                    intent_id, rid, count, amount, fee=cost,
                    expected_order=expected_order)
            return self._snapshot()

    def record_mixed_terminal_buy_fills(self, intent_id, *, expected_order,
                                        prior_receipts, new_receipts):
        """Check the prior settled prefix and post a new synthetic batch.

        The book prefix must match the ledger's already recorded receipts
        exactly. Do not guess which missing/substituted receipt was settled.
        The lock covers validation and all book writes, not the separate
        ledger or venue. Failure retains the original book state.
        """
        error = "TERMINAL_BUY_RESERVATION_DIVERGENCE"
        # An empty ledger prefix is valid only when the book also has
        # no previous fills for this intent; prove that under the write lock.
        if not new_receipts:
            raise ValueError(error)
        with self._write():
            self._snapshot()
            row = self._db.execute(
                "SELECT symbol,qty,limit_price,stop_price,filled,status "
                "FROM main.buy_intents WHERE id=?", (intent_id,)).fetchone()
            actual = tuple(
                (fill_id, qty, _decimal(price), _decimal(fee))
                for fill_id, qty, price, fee in self._db.execute(
                    "SELECT id,qty,price,fee FROM main.hypothetical_fills "
                    "WHERE intent_id=? ORDER BY id", (intent_id,)))
            all_ids = [f[0] for f in (*prior_receipts, *new_receipts)]
            if (row is None or row[5] != "OPEN"
                    or (row[0], row[1], _decimal(row[2]), _decimal(row[3]))
                        != expected_order
                    or actual != prior_receipts
                    or row[4] != sum(f[1] for f in prior_receipts)
                    or len(set(all_ids)) != len(all_ids)
                    or not 0 < row[4] + sum(f[1] for f in new_receipts) < row[1]):
                raise ValueError(error)
            for fill_id, qty, price, fee in new_receipts:
                self._record_buy_fill_locked(
                    intent_id, fill_id, qty, price, fee=fee,
                    expected_order=expected_order)
            return self._snapshot()

    def _record_buy_fill_locked(self, intent_id, fill_id, qty, price, *,
                                fee, expected_order, _loss_fence=None):
        """Shared synthetic settlement; caller owns rollback and commit."""
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if (not isinstance(intent_id, str) or not _ID.fullmatch(intent_id)
                or not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                or not _integer_shares(qty) or not _money(price, positive=True)
                or not _money(fee)):
            raise ValueError("INVALID_SYNTHETIC_FILL")
        if expected_order is not None:
            identity = self._db.execute(
                "SELECT symbol,qty,limit_price,stop_price FROM buy_intents WHERE id=?",
                (intent_id,),
            ).fetchone()
            if (identity is None or
                    (identity[0], identity[1], _decimal(identity[2]),
                     _decimal(identity[3])) != expected_order):
                raise ValueError("TERMINAL_BUY_RESERVATION_DIVERGENCE")
        existing = self._db.execute(
            "SELECT intent_id,qty,price,fee FROM hypothetical_fills WHERE id=?",
            (fill_id,),
        ).fetchone()
        if existing:
            if existing != (intent_id, qty, str(price), str(fee)):
                # Values with numerically equal but different decimal spelling
                # count as the same semantic fill receipt.
                if (existing[0] != intent_id or existing[1] != qty or
                        D(existing[2]) != price or D(existing[3]) != fee):
                    raise ValueError("CONFLICTING_FILL_ID")
            return self._snapshot()
        if _loss_fence is not None:
            # This is not a general allow-halted switch. Only the consumed,
            # exact-receipt LOSS owner on this connection may post a new
            # already-incurred obligation while the durable book halt stays set.
            from ._pinned_loss_incurred import _LossIncurredCommitFence
            if type(_loss_fence) is not _LossIncurredCommitFence:
                raise ValueError("INVALID_LOSS_RECONCILIATION_FENCE")
            _loss_fence._authorize_halted_book_fill(
                self, intent_id, fill_id, qty, price, fee, expected_order)
        elif self._meta("halted") == "1":
            raise ValueError("PAPER_BOOK_HALTED")
        if self._db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone():
            raise ValueError("BUY_AFTER_SELL_UNSUPPORTED")
        row = self._db.execute(
            "SELECT qty,filled,limit_price,stop_price,fee_budget,fees_paid,status "
            "FROM buy_intents WHERE id=?", (intent_id,),
        ).fetchone()
        if row is None or row[6] != "OPEN":
            raise ValueError("NO_OPEN_INTENT")
        total, filled, limit, stop, fee_budget, fees_paid, _ = row
        # Every synthetic receipt must preserve its full cash and fee
        # liability. A subcent fee may otherwise round out of cost,
        # reporting more virtual cash than is truly available.
        try:
            with localcontext() as context:
                context.traps[Inexact] = True
                updated_fees = D(fees_paid) + fee
                cost = qty * price + fee
                cash_before = D(self._meta("cash"))
                cash_after = cash_before - cost
        except DecimalException as exc:
            raise ValueError("UNREPRESENTABLE_LEDGER_ARITHMETIC") from exc
        if (filled + qty > total or price > D(limit) or
                price <= D(stop) or updated_fees > D(fee_budget)):
            raise ValueError("FILL_EXCEEDS_LIMITS")
        if cost > cash_before:
            raise ValueError("INSUFFICIENT_CASH_AT_FILL")
        self._db.execute(
            "INSERT INTO hypothetical_fills(id,intent_id,qty,price,fee) VALUES(?,?,?,?,?)",
            (fill_id, intent_id, qty, str(price), str(fee)),
        )
        self._db.execute(
            "UPDATE main.book_meta SET value=? WHERE key='cash'",
            (str(cash_after),),
        )
        self._db.execute(
            "UPDATE buy_intents SET filled=?, fees_paid=?, status=? WHERE id=?",
            (filled + qty, str(updated_fees),
             "FILLED" if filled + qty == total else "OPEN", intent_id),
        )
        return self._snapshot()


    def _record_checked_buy_fill_locked(self, intent_id, fill_id, qty, price, *,
                                        fee, expected_order, _loss_fence=None):
        """Checked provisional BUY fill for the disconnected shared owner.

        Reuse the existing receipt arithmetic, but verify the entire intended
        accounting delta. A valid reconstructed snapshot alone cannot detect
        a sibling guard mutation or a different internally consistent fill.
        The owner must still bind the venue receipt and ledger and roll back.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if expected_order is None or self._guard_state()[0] != "CLEAR":
            raise ValueError("CHECKED_BUY_FILL_PRECONDITION")
        before = self._transaction_rows()
        changes = self._db.total_changes
        loss_kwargs = {} if _loss_fence is None else {"_loss_fence": _loss_fence}
        result = self._record_buy_fill_locked(
            intent_id, fill_id, qty, price, fee=fee,
            expected_order=expected_order, **loss_kwargs)
        if any(row[0] == fill_id for row in before[2]):
            expected, count = before, 0
        else:
            row = next(row for row in before[1] if row[0] == intent_id)
            with localcontext() as context:
                context.traps[Inexact] = True
                cash = D(dict(before[0])["cash"]) - (qty * price + fee)
                paid = D(row[7]) + fee
            filled = row[6] + qty
            successor = row[:6] + (filled, str(paid),
                                   "FILLED" if filled == row[2] else "OPEN")
            metadata = tuple((key, str(cash) if key == "cash" else value)
                             for key, value in before[0])
            intents = tuple(successor if item[0] == intent_id else item
                            for item in before[1])
            fills = tuple(sorted((*before[2],
                                  (fill_id, intent_id, qty, str(price), str(fee))),
                                 key=lambda item: item[0]))
            expected = (metadata, intents, fills) + before[3:]
            count = 3
        if (self._db.total_changes - changes != count
                or self._raw_transaction_rows() != expected):
            raise ValueError("BUY_FILL_WRITE_MISMATCH")
        return result

    def record_hypothetical_sell(self, fill_id: str, symbol: str,
                                 qty: int, price: D, *, fee: D = D(0),
                                 allow_halted: bool = False):
        """Atomically record a caller-invented SELL receipt in the BUY book.

        This is deliberately NOT a sell order/authorization API. It has no
        quote, timestamp, external fill provenance or automated executor.
        SELLs require a fully resolved BUY book; after the first SELL, no
        additional BUY may be reserved in this limited accounting phase.
        With allow_halted=True, a trusted, independently reconciled reduce-only
        paper manager may settle an existing long position during a persistent
        DAILY_LOSS_HALT. Manual kill files are checked by that manager and
        must never be bypassed by this bookkeeping option. Default denies it.

        """
        with self._write():
            return self._record_sell_fill_locked(
                fill_id, symbol, qty, price, fee=fee,
                allow_halted=allow_halted)

    def _record_sell_fill_locked(self, fill_id, symbol, qty, price, *,
                                 fee, allow_halted):
        """Existing synthetic SELL accounting under a caller-owned lock."""
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if (not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or not _integer_shares(qty)
                or type(price) is not D or not _money(price, positive=True)
                or type(fee) is not D or not _money(fee)
                or type(allow_halted) is not bool):
            raise ValueError("INVALID_SYNTHETIC_SELL")
        state = self._snapshot()
        existing = self._db.execute(
            "SELECT symbol,qty,price,fee FROM hypothetical_sells WHERE id=?",
            (fill_id,)).fetchone()
        if existing:
            if (existing[0] != symbol or existing[1] != qty
                    or _decimal(existing[2]) != price
                    or _decimal(existing[3]) != fee):
                raise ValueError("CONFLICTING_SELL_FILL_ID")
            return state
        if state.halted and not allow_halted:
            raise ValueError("PAPER_BOOK_HALTED")
        if state.pending:
            raise ValueError("PENDING_BUY_RECONCILIATION")
        found = next(((held, basis) for name, held, basis in state.positions
                      if name == symbol), None)
        if found is None or qty > found[0]:
            raise ValueError("SYNTHETIC_OVERSELL")
        held, basis = found
        try:
            with localcontext() as context:
                context.prec = 50
                gross = price * qty
                if fee > gross:
                    raise ValueError("SELL_FEE_EXCEEDS_PROCEEDS")
                retired = (basis if qty == held else
                           (basis * qty / held).quantize(
                               D("0.01"), rounding=ROUND_HALF_EVEN))
                proceeds = gross - fee
                new_cash = state.cash + proceeds
                # No fractional-cent cash or corrupted basis.
                if (not new_cash.is_finite() or new_cash < 0
                        or retired <= 0
                        or new_cash != new_cash.quantize(D("0.01"))):
                    raise ValueError("INVALID_SELL_ACCOUNTING")
            next_sequence = self._db.execute(
                "SELECT COUNT(*) FROM hypothetical_sells").fetchone()[0] + 1
        except DecimalException as exc:
            raise ValueError("INVALID_SELL_ACCOUNTING") from exc
        self._db.execute(
            "INSERT INTO hypothetical_sells"
            "(id,sequence,symbol,qty,price,fee,basis_retired) "
            "VALUES(?,?,?,?,?,?,?)",
            (fill_id, next_sequence, symbol, qty, str(price),
             str(fee), str(retired)))
        self._db.execute(
            "UPDATE main.book_meta SET value=? WHERE key='cash'",
            (str(new_cash),))
        return self._snapshot()

    def _record_checked_sell_fill_locked(self, fill_id, symbol, qty, price, *, fee):
        """Provisional noncommitting SELL fixture; not venue authorization.

        Preserve the existing arithmetic and prohibit halt/quarantine bypass.
        A caller must still bind an exact venue receipt and ledger transition
        under the shared financial owner before operational settlement.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if self._guard_state()[0] != "CLEAR":
            raise ValueError("CHECKED_SELL_FILL_PRECONDITION")
        before = self._transaction_rows()
        state = self._snapshot()
        changes = self._db.total_changes
        result = self._record_sell_fill_locked(
            fill_id, symbol, qty, price, fee=fee, allow_halted=False)
        if any(row[0] == fill_id for row in before[3]):
            expected, count = before, 0
        else:
            held, basis = next((held, basis) for name, held, basis
                               in state.positions if name == symbol)
            with localcontext() as context:
                context.prec = 50
                gross = price * qty
                retired = (basis if qty == held else
                           (basis * qty / held).quantize(
                               D("0.01"), rounding=ROUND_HALF_EVEN))
                cash = state.cash + (gross - fee)
            metadata = tuple((key, str(cash) if key == "cash" else value)
                             for key, value in before[0])
            sells = (*before[3], (fill_id, len(before[3]) + 1,
                                  symbol, qty, str(price), str(fee), str(retired)))
            expected = (metadata, before[1], before[2], sells) + before[4:]
            count = 2
        if (self._db.total_changes - changes != count
                or self._raw_transaction_rows() != expected):
            raise ValueError("SELL_FILL_WRITE_MISMATCH")
        return result

    def _validate_partial_terminal_release_locked(self, intent_id, row,
                                                  expected_settled_order):
        """Check settled identity without publishing any terminal mutation."""
        error = "TERMINAL_BUY_RESERVATION_DIVERGENCE"
        identity, receipts = expected_settled_order
        self._snapshot()
        actual = tuple(
            (fill_id, qty, _decimal(price), _decimal(fee))
            for fill_id, qty, price, fee in self._db.execute(
                "SELECT id,qty,price,fee FROM main.hypothetical_fills "
                "WHERE intent_id=? ORDER BY id", (intent_id,)))
        if (row is None
                or (row[1], row[2], _decimal(row[3]), _decimal(row[4])) != identity
                or row[0] not in ("OPEN", "CANCELLED")
                or not 0 < row[5] < row[2]
                or sum(fill[1] for fill in receipts) != row[5]
                or actual != receipts):
            raise ValueError(error)

    def _preflight_partial_terminal_release(self, intent_id, *,
                                            expected_settled_order):
        """Legacy consistency check only; not a receipt or cross-store fence."""
        if not isinstance(intent_id, str) or not _ID.fullmatch(intent_id):
            raise ValueError("INVALID_INTENT_ID")
        with self._write():
            row = self._db.execute(
                "SELECT status,symbol,qty,limit_price,stop_price,filled,fees_paid "
                "FROM main.buy_intents WHERE id=?", (intent_id,)).fetchone()
            self._validate_partial_terminal_release_locked(
                intent_id, row, expected_settled_order)

    def cancel_remaining(self, intent_id: str, *, expected_unfilled_order=None,
                         expected_settled_order=None):
        """Release a hold; checked paths bind immutable identity and receipts.

        Partial terminal release requires every already-settled book receipt
        to match the caller's validated ledger/venue receipts under this write
        lock. It does not authenticate the caller or settle a missing fill.
        """
        if not isinstance(intent_id, str) or not _ID.fullmatch(intent_id):
            raise ValueError("INVALID_INTENT_ID")
        with self._write():
            row = self._db.execute(
                "SELECT status,symbol,qty,limit_price,stop_price,filled,fees_paid "
                "FROM buy_intents WHERE id=?", (intent_id,)).fetchone()
            if row is None:
                raise ValueError("UNKNOWN_INTENT")
            if expected_unfilled_order is not None:
                identity = (row[1], row[2], _decimal(row[3]), _decimal(row[4]))
                if (identity != expected_unfilled_order or row[5] != 0
                        or _decimal(row[6]) != 0 or row[0] == "FILLED"):
                    raise ValueError("LOCAL_REJECTION_RESERVATION_DIVERGENCE")
            if expected_settled_order is not None:
                error = "TERMINAL_BUY_RESERVATION_DIVERGENCE"
                if expected_unfilled_order is not None:
                    raise ValueError(error)
                self._validate_partial_terminal_release_locked(
                    intent_id, row, expected_settled_order)
                before = self._raw_transaction_rows()
                changes = self._db.total_changes
                if row[0] == "OPEN":
                    self._db.execute(
                        "UPDATE main.buy_intents SET status='CANCELLED' WHERE id=?",
                        (intent_id,))
                expected = (before[0], tuple(
                    (*entry[:-1], "CANCELLED") if entry[0] == intent_id else entry
                    for entry in before[1])) + before[2:]
                if (self._db.total_changes - changes != (row[0] == "OPEN")
                        or self._raw_transaction_rows() != expected):
                    raise ValueError(error)
                return self._snapshot()
            if row[0] == "OPEN":
                self._db.execute("UPDATE buy_intents SET status='CANCELLED' WHERE id=?", (intent_id,))
            return self._snapshot()
