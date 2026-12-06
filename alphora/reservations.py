"""Durable *offline* BUY reservations and bounded hypothetical SELL receipts.

No brokers, network, quotes, automated strategies or authenticated fills exist.
External reconciliation and independently verified market marks remain mandatory.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal as D, DecimalException, Inexact, ROUND_HALF_EVEN, localcontext
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .risk import (BuyProposal, PaperAccount, RiskPolicy, DEFAULT_RISK_POLICY,
                   INITIAL_EQUITY, validate_buy)

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")


def _money(value, *, positive=False):
    return isinstance(value, D) and value.is_finite() and (value > 0 if positive else value >= 0)


def _integer_shares(value):
    return type(value) is int and 0 < value <= 1_000_000_000


def _decimal(value):
    try:
        return D(value)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise ValueError("BOOK_STATE_CORRUPT") from exc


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
    # The only supported runtime session is the genesis session. Populated
    # from the durable opening cash, never a caller-supplied account mark.
    session_open_equity: D = INITIAL_EQUITY


class OfflineReservations:
    """SQLite-transactional cash reservations and synthetic partial-fill receipts.

    This is **not** an order management system or executable broker adapter.
    It does not derive equity from current market quotes, nor support exits,
    corporate actions, costs beyond caller-budgeted fees or session rollover.
    """

    def __init__(self, path, *, session_id: str, starting_cash: D = INITIAL_EQUITY,
                 policy: RiskPolicy = DEFAULT_RISK_POLICY):
        if (not isinstance(path, (str, Path)) or not str(path).strip()
                or str(path).lower().startswith("file:")
                or str(path) == ":memory:" or "\x00" in str(path)
                or not isinstance(session_id, str) or not _ID.fullmatch(session_id)
                or type(starting_cash) is not D or starting_cash != INITIAL_EQUITY
                or not isinstance(policy, RiskPolicy)):
            raise ValueError("INVALID_PAPER_BOOK")
        self._policy = policy
        self._session = session_id
        # Policy identity is pinned to a session; it cannot be loosened during
        # a running/reopened book without creating a new reviewed session.
        if not policy.fingerprint():
            raise ValueError("INVALID_PAPER_BOOK")
        # Only an absent SQLite path can bootstrap a new CLEAR guard. Any
        # pre-existing unversioned database is ambiguous: even a flat book
        # may have seen FATAL before this guard schema was introduced.
        # Never infer a safe prior reconciliation from empty positions.
        fresh_storage = not Path(path).exists()
        self._db = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        try:
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            with self._write():
                self._db.execute("CREATE TABLE IF NOT EXISTS book_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                self._db.execute("""CREATE TABLE IF NOT EXISTS buy_intents (
                    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
                    limit_price TEXT NOT NULL, stop_price TEXT NOT NULL,
                    fee_budget TEXT NOT NULL, filled INTEGER NOT NULL DEFAULT 0,
                    fees_paid TEXT NOT NULL DEFAULT '0', status TEXT NOT NULL DEFAULT 'OPEN'
                )""")
                self._db.execute("""CREATE TABLE IF NOT EXISTS hypothetical_fills (
                    id TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES buy_intents(id),
                    qty INTEGER NOT NULL CHECK(qty>0), price TEXT NOT NULL, fee TEXT NOT NULL
                )""")
                self._db.execute("""CREATE TABLE IF NOT EXISTS hypothetical_sells (
                    id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE,
                    symbol TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
                    price TEXT NOT NULL, fee TEXT NOT NULL,
                    basis_retired TEXT NOT NULL
                )""")
                meta = dict(self._db.execute("SELECT key,value FROM book_meta"))
                fresh_bootstrap = False
                if not meta:
                    # Missing metadata in a pre-existing file could indicate
                    # deletion/corruption of the prior book, not a new one.
                    if not fresh_storage:
                        raise ValueError("BOOK_STATE_CORRUPT")
                    if (self._db.execute("SELECT 1 FROM buy_intents LIMIT 1").fetchone()
                            or self._db.execute("SELECT 1 FROM hypothetical_fills LIMIT 1").fetchone()
                            or self._db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone()):
                        raise ValueError("BOOK_STATE_CORRUPT")
                    self._db.executemany("INSERT INTO book_meta(key,value) VALUES(?,?)", [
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
                schema_version = self._db.execute("PRAGMA user_version").fetchone()[0]
                self._db.execute("""CREATE TABLE IF NOT EXISTS reconciliation_guard (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    state TEXT NOT NULL CHECK(state IN ('CLEAR','CHECKING','FATAL')),
                    token TEXT
                )""")
                if schema_version == 0:
                    if self._db.execute(
                            "SELECT COUNT(*) FROM reconciliation_guard"
                    ).fetchone()[0]:
                        raise ValueError("BOOK_STATE_CORRUPT")
                    # Upgrade existing v0 books into durable FATAL quarantine,
                    # including occupied, fully filled, cancelled, or flat
                    # portfolios. Prior reconciliation safety is unknowable.
                    # Accepted synthetic fills can still settle while guarded.
                    state = "CLEAR" if fresh_bootstrap else "FATAL"
                    self._db.execute(
                        "INSERT INTO reconciliation_guard(id,state,token) "
                        "VALUES(1,?,NULL)", (state,))
                    self._db.execute("PRAGMA user_version=1")
                elif schema_version != 1:
                    raise ValueError("BOOK_STATE_CORRUPT")
                # Reopening a corrupted persisted book must fail before any
                # new reservations or hypothetical fills can be recorded.
                self._guard_state()
                # The requested identity has matched the persisted metadata.
                # If reconstruction observes corruption under a valid guard,
                # persist FATAL before rejecting the reopen.
                # A mismatched caller above must not invalidate a valid token.
                snapshot, fault = self._snapshot_or_quarantine()
                if fault is None:
                    # Older books may have committed a final SELL before
                    # the separate loss observer ran. The reconstructed flat
                    # cash is sufficient evidence; do not wait for replay,
                    # a runner, or a caller-provided mark to enforce the halt.
                    # Failure rolls back this open and no handle is returned.
                    self._halt_if_flat_loss(snapshot)
            if fault is not None:
                raise fault
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def close(self):
        self._db.close()

    def _meta(self, key):
        item = self._db.execute("SELECT value FROM book_meta WHERE key=?", (key,)).fetchone()
        if item is None:
            raise ValueError("BOOK_STATE_CORRUPT")
        return item[0]

    def _guard_state(self):
        rows = self._db.execute(
            "SELECT id,state,token FROM reconciliation_guard").fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            raise ValueError("BOOK_STATE_CORRUPT")
        _ident, state, token = rows[0]
        if (state == "CHECKING"
                and (type(token) is not str
                     or not re.fullmatch(r"[0-9a-f]{32}", token))):
            raise ValueError("BOOK_STATE_CORRUPT")
        if state not in ("CLEAR", "CHECKING", "FATAL") or (
                state != "CHECKING" and token is not None):
            raise ValueError("BOOK_STATE_CORRUPT")
        return state, token

    def _transaction_rows(self):
        """Read-only exact book state; does not mutate or clear quarantine."""
        self._snapshot()
        self._guard_state()
        return self._raw_transaction_rows()

    def _raw_transaction_rows(self):
        """Capture raw evidence even if accounting reconstruction fails."""
        return (
            tuple(self._db.execute("SELECT * FROM book_meta ORDER BY key")),
            tuple(self._db.execute("SELECT * FROM buy_intents ORDER BY id")),
            tuple(self._db.execute("SELECT * FROM hypothetical_fills ORDER BY id")),
            tuple(self._db.execute("SELECT * FROM hypothetical_sells ORDER BY sequence")),
            tuple(self._db.execute("SELECT * FROM reconciliation_guard ORDER BY id")),
            self._db.execute("PRAGMA user_version").fetchone(),
        )

    def _persist_guard(self, state, token):
        """Verify the exact guard-only delta, including corrupt raw evidence."""
        # A FATAL transition can follow a failed snapshot reconstruction.
        # Do not require a valid book to preserve its existing raw evidence.
        self._guard_state()
        before = self._raw_transaction_rows()
        expected = before[:4] + (((1, state, token),),) + before[5:]
        # SQLite total_changes includes trigger/FK side effects, unlike
        # cursor.rowcount. A safety-only update must write exactly one row
        # across the entire connection, even in another enrolled component.
        changes_before = self._db.total_changes
        updated = self._db.execute(
            "UPDATE reconciliation_guard SET state=?,token=? WHERE id=1",
            (state, token))
        if (updated.rowcount != 1
                or self._db.total_changes - changes_before != 1
                or self._guard_state() != (state, token)
                or self._raw_transaction_rows() != expected):
            raise ValueError("RECONCILIATION_GUARD_WRITE_MISMATCH")

    def reconciliation_guarded(self):
        """Report reconciliation guard only after validating persisted state.

        This status query is used during runner admission. Corruption observed
        under a valid guard must persist FATAL, just as snapshot() does.
        A subsequent repair cannot restore trusted CLEAR.
        """
        with self._validated_write():
            guarded = self._guard_state()[0] != "CLEAR"
        return guarded

    def begin_reconciliation(self):
        """Durably guard BUY dispatch BEFORE reading potentially divergent truth.

        A crash after this commit, including after observing FATAL but before
        recording its verdict, leaves CHECKING and blocks new BUYs on reopen.
        An overlapping/replayed check cannot silently clear a prior guard.
        """
        token = uuid4().hex
        with self._write():
            _, fault = self._snapshot_or_quarantine()
            if fault is None:
                if self._guard_state()[0] != "CLEAR":
                    return None
                self._persist_guard("CHECKING", token)
        if fault is not None:
            raise fault
        return token

    def finish_reconciliation(self, token, *, fatal):
        """Latch FATAL or clear only the matching in-flight CLEAN/WARN check.

        None means this caller did not own the guard; it may never clear it.
        Keeping a guard is intentionally conservative, not session recovery.
        """
        if type(fatal) is not bool or (token is not None
                and (type(token) is not str
                     or not re.fullmatch(r"[0-9a-f]{32}", token))):
            raise ValueError("INVALID_RECONCILIATION_RECEIPT")
        with self._write():
            state, existing = self._guard_state()
            if fatal:
                self._persist_guard("FATAL", None)
                return True
            if token is not None and (state != "CHECKING" or existing != token):
                raise ValueError("RECONCILIATION_GUARD_CONFLICT")
            # Even a caller without a token must not receive a safe guard
            # status over corrupt accounting. Validate under the same lock
            # and commit quarantine before propagating the fault.
            _, fault = self._snapshot_or_quarantine()
            if fault is None:
                if token is None:
                    return state != "CLEAR"
                self._persist_guard("CLEAR", None)
        if fault is not None:
            raise fault
        return False

    def _snapshot_or_quarantine(self):
        """Validate under the caller's write lock; commit observed FATAL first.

        The caller must raise the returned fault only after committing.
        This is local integrity containment, not authenticated storage.
        """
        try:
            return self._snapshot(), None
        except ValueError as fault:
            # A malformed/missing guard is itself untrusted: do not reseed it.
            # A valid CLEAR guard is no excuse to forget observed corruption.
            if self._guard_state()[0] != "FATAL":
                self._persist_guard("FATAL", None)
            return None, fault

    @contextmanager
    def _validated_write(self, *, allow_terminal_halt=False,
                         financial_mutation=False):
        """Preflight and preserve safety state under the accounting lock.

        If a valid guard observes existing corruption, commit ONLY the FATAL
        guard before raising; no accounting operation has started. Errors
        after yielding still roll back the entire accounting transaction.
        Ordinary accounting (including allowed reduce-only SELL settlement)
        must not alter either safety record. Only explicit halt paths may
        change the permanent flag from zero to one, never the reverse.
        """
        with self._write():
            snapshot, fault = self._snapshot_or_quarantine()
            if fault is None:
                # Fence standalone cash/receipt changes under the same write
                # lock. Explicit safety observations and diagnostic reads may
                # still persist quarantine or a one-way halt independently.
                if financial_mutation and self._db.execute(
                        "SELECT 1 FROM main.sqlite_master "
                        "WHERE lower(name) IN ('ledger_meta', 'enrollment') LIMIT 1"
                        ).fetchone() is not None:
                    raise ValueError("COMBINED_BOOK_OWNER_REQUIRED")
                guard_before = self._guard_state()
                halt_before = self._meta("halted")
                yield snapshot
                halt_after = self._meta("halted")
                if (self._guard_state() != guard_before
                        or (halt_after != halt_before and not (
                            allow_terminal_halt and halt_before == "0"
                            and halt_after == "1"))):
                    raise ValueError("ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH")
        if fault is not None:
            raise fault

    def _snapshot(self):
        # The runtime is still single-session. A live handle must enforce
        # the same immutable session/policy identity as a reopened handle.
        # An edited metadata row cannot act as a rollover or policy apply.
        meta = dict(self._db.execute("SELECT key,value FROM book_meta"))
        if (set(meta) != {"session_id", "starting_cash", "cash", "halted", "risk_policy"}
                or meta["session_id"] != self._session
                or meta["risk_policy"] != self._policy.fingerprint()):
            raise ValueError("BOOK_STATE_CORRUPT")
        opening = _decimal(meta["starting_cash"])
        # The current schema has no authorized rollover. Do not interpret a
        # modified genesis baseline as a new session, even on a live handle.
        if not _money(opening, positive=True) or opening != INITIAL_EQUITY:
            raise ValueError("BOOK_STATE_CORRUPT")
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
        holdings = {}
        fill_totals = {}
        spent_cash = D(0)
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
            held_qty, old_cost = holdings.get(symbol, (0, D(0)))
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    updated_fees = old_fees + fee
                    updated_cost = old_cost + qty * price + fee
                    spent_cash += qty * price + fee
            except DecimalException as exc:
                raise ValueError("BOOK_STATE_CORRUPT") from exc
            fill_totals[intent_id] = (old_qty + qty, updated_fees)
            holdings[symbol] = held_qty + qty, updated_cost
        # Replay SELLs in sequence after all BUYs. New BUYs are forbidden
        # after the first SELL in this bounded phase, so chronological order
        # cannot be reordered to create synthetic short exposure.
        sold_cash = D(0)
        realized = D(0)
        sell_sequence = 0
        rows = self._db.execute(
            "SELECT id,sequence,symbol,qty,price,fee,basis_retired "
            "FROM hypothetical_sells ORDER BY sequence").fetchall()
        if rows and active:
            raise ValueError("BOOK_STATE_CORRUPT")
        for sell_id, sequence, symbol, qty, price_raw, fee_raw, basis_raw in rows:
            price, fee, basis_retired = map(_decimal, (price_raw, fee_raw, basis_raw))
            old_qty, old_cost = holdings.get(symbol, (0, D(0)))
            if (not isinstance(sell_id, str) or not _ID.fullmatch(sell_id)
                    or type(sequence) is not int or sequence != sell_sequence + 1
                    or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                    or not _integer_shares(qty) or qty > old_qty
                    or not _money(price, positive=True) or not _money(fee)
                    or not _money(basis_retired, positive=True)
                    or fee > price * qty or old_qty < 1):
                raise ValueError("BOOK_STATE_CORRUPT")
            try:
                with localcontext() as context:
                    context.prec = 50
                    # Partial cost basis is deliberately half-even cent
                    # rounded; unlike cash arithmetic it may be inexact.
                    context.traps[Inexact] = False
                    expected_basis = (old_cost if qty == old_qty else
                                      (old_cost * qty / old_qty).quantize(
                                          D("0.01"), rounding=ROUND_HALF_EVEN))
                    proceeds = qty * price - fee
                    sold_cash += proceeds
                    realized += proceeds - expected_basis
                    remaining_cost = old_cost - expected_basis
            except DecimalException as exc:
                raise ValueError("BOOK_STATE_CORRUPT") from exc
            if (expected_basis != basis_retired or remaining_cost < 0
                    or (qty != old_qty and remaining_cost <= 0)):
                raise ValueError("BOOK_STATE_CORRUPT")
            if qty == old_qty:
                del holdings[symbol]
            else:
                holdings[symbol] = (old_qty - qty, remaining_cost)
            sell_sequence += 1
        try:
            with localcontext() as context:
                context.traps[Inexact] = True
                reconstructed_cash = cash + spent_cash - sold_cash
                available_cash = cash - reserved
        except DecimalException as exc:
            raise ValueError("BOOK_STATE_CORRUPT") from exc
        if (reserved > cash or reconstructed_cash != opening
                or any(fill_totals.get(ident, (0, D(0))) != (row[5], row[6])
                       for ident, row in intents.items())):
            raise ValueError("BOOK_STATE_CORRUPT")
        return PaperBookSnapshot(cash, reserved, available_cash,
                                 tuple((sym, *holdings[sym]) for sym in sorted(holdings)),
                                 tuple(active), (halted == "1" or self._guard_state()[0] != "CLEAR"),
                                 self._session,
                                 realized, opening)

    def snapshot(self):
        # Serialize validation with CLEAN guard release. Observed corruption
        # must persist FATAL even when the bad metadata is later restored.
        with self._write():
            result, fault = self._snapshot_or_quarantine()
        if fault is not None:
            raise fault
        return result

    def terminal_halted(self):
        """Read the permanent session halt, excluding temporary CHECKING.

        This does not grant permission to dispatch or settle any order.
        """
        with self._validated_write():
            return self._meta("halted") == "1"

    def _persist_terminal_halt(self):
        # snapshot().halted also includes CHECKING. It cannot prove that
        # the permanent halt was written before a runner releases its guard.
        guard_before = self._guard_state()
        before = self._raw_transaction_rows()
        expected_meta = tuple((key, "1" if key == "halted" else value)
                              for key, value in before[0])
        expected = (expected_meta,) + before[1:]
        changes_before = self._db.total_changes
        updated = self._db.execute(
            "UPDATE book_meta SET value='1' WHERE key='halted'")
        if (updated.rowcount != 1
                or self._db.total_changes - changes_before != 1
                or self._meta("halted") != "1"
                or self._guard_state() != guard_before
                or self._raw_transaction_rows() != expected):
            raise ValueError("PAPER_BOOK_HALT_WRITE_MISMATCH")

    def _halt_if_flat_loss(self, state):
        """Persist a loss proven by settled cash, without a market mark.

        Called under the accounting transaction, including on a SELL retry.
        With no holdings, equity is cash; reserved cash is not a loss.
        This does not authorize rollover or infer marks for open positions.
        """
        if state.positions or self._meta("halted") == "1":
            return state
        try:
            with localcontext() as context:
                context.prec = 80
                context.traps[Inexact] = True
                floor = state.session_open_equity * (
                    D(1) - self._policy.daily_loss_fraction)
        except DecimalException as exc:
            raise ValueError("UNREPRESENTABLE_ACCOUNT_MARK") from exc
        if state.cash <= floor:
            self._persist_terminal_halt()
            return self._snapshot()
        return state

    def halt(self):
        """One-way manual pause for this session (including across restarts)."""
        # A missing or corrupt halt row must not produce a successful pause
        # acknowledgement. Validate before mutation and retain the FATAL
        # quarantine on observed corruption, including after metadata repair.
        with self._validated_write(allow_terminal_halt=True):
            self._persist_terminal_halt()

    def observe_daily_loss(self, account: PaperAccount, *, reconciled: bool = False):
        """Persist a one-way offline halt from a caller-asserted account mark.

        This is an explicit observation operation, NOT a live monitoring feed.
        Reconciliation and mark authenticity remain the caller's responsibility.
        It must also run on idempotent reservation retries, which otherwise skip
        the pre-trade risk gate.
        """
        if not isinstance(account, PaperAccount) or reconciled is not True:
            raise ValueError("INVALID_OR_UNRECONCILED_ACCOUNT")
        with self._validated_write(allow_terminal_halt=True) as snapshot:
            # The public snapshot is also halted while reconciliation is
            # CHECKING/FATAL. Only an already-persisted terminal halt may
            # skip the loss observer: the guard must not swallow a real
            # breached mark that needs a permanent book_meta write.
            if self._meta("halted") == "1":
                return snapshot
            if (account.session_id != snapshot.session_id
                    or account.session_open_equity != snapshot.session_open_equity
                    or account.cash != snapshot.cash):
                raise ValueError("UNRECONCILED_CASH_OR_SESSION")
            if (type(account.equity) is not D or not _money(account.equity, positive=True)
                    or type(account.day_pnl) is not D or not account.day_pnl.is_finite()
                    or type(account.halted) is not bool):
                raise ValueError("INVALID_ACCOUNT_STATE")
            # Use the book's pinned effective daily-loss policy, not the
            # global 2% default. Observation must durably stop a stricter
            # session at its own inclusive boundary even with no new BUY.
            # Full session-opening-equity rollover is still unsupported (#42):
            # this book deliberately accepts only the original $100k session.
            try:
                with localcontext() as context:
                    context.prec = 80
                    context.traps[Inexact] = True
                    loss_floor = -(snapshot.session_open_equity * self._policy.daily_loss_fraction)
                    equity_floor = snapshot.session_open_equity + loss_floor
            except DecimalException as exc:
                raise ValueError("UNREPRESENTABLE_ACCOUNT_MARK") from exc
            # Compare absolute equity as well as caller-asserted day P&L;
            # the one-way halt is persisted inside this SQLite transaction.
            if (account.halted or account.day_pnl <= loss_floor
                    or account.equity <= equity_floor):
                self._persist_terminal_halt()
                return self._snapshot()
            # A finite Decimal can still overflow the active arithmetic
            # context, or round a near-boundary P&L comparison. Such marks
            # are not a trustworthy reconciled snapshot: veto fail-closed.
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    day_change = account.equity - snapshot.session_open_equity
                    pnl_gap = abs(day_change - account.day_pnl)
            except DecimalException as exc:
                raise ValueError("UNREPRESENTABLE_ACCOUNT_MARK") from exc
            if account.cash > account.equity or pnl_gap > D("0.01"):
                raise ValueError("INCONSISTENT_ACCOUNT_STATE")
            return snapshot

    def reserve_buy(self, intent_id: str, account: PaperAccount,
                    proposal: BuyProposal, *, fee_budget: D = D(0),
                    reconciled: bool = False):
        """Reserve virtual cash; NEVER communicate this intent to any venue."""
        if (not isinstance(intent_id, str) or not _ID.fullmatch(intent_id)
                or not isinstance(account, PaperAccount)
                or not isinstance(proposal, BuyProposal)
                or not _money(fee_budget)
                or reconciled is not True):
            raise ValueError("INVALID_OR_UNRECONCILED_INTENT")
        # Preserve the established already-halted rejection contract while
        # recording new loss observations even on idempotent retries.
        if self.snapshot().halted:
            # A temporary reconciliation quarantine must still reject BUYs,
            # but must not swallow a reconciled breach on this entry path.
            # The observer skips an already-persisted terminal halt and
            # commits any new one before we raise outside its transaction.
            self.observe_daily_loss(account, reconciled=reconciled)
            raise ValueError("PAPER_BOOK_HALTED")
        observed = self.observe_daily_loss(account, reconciled=reconciled)
        if observed.halted:
            raise ValueError("RISK_VETO:DAILY_LOSS_HALT")
        with self._validated_write(allow_terminal_halt=True,
                                   financial_mutation=True) as snapshot:
            # Honor a committed checkpoint veto even before separate book
            # halt propagation. This does not authorize legacy dispatch.
            from .session_equity_history import reject_checkpoint_buy_veto
            reject_checkpoint_buy_veto(self._db, snapshot, self._policy)
            result = self._reserve_buy_under_lock(
                intent_id, account, proposal, fee_budget, snapshot,
                persist_loss=True)
            if result is not None:
                return result
        # A terminal loss observation must commit before raising the veto.
        raise ValueError("RISK_VETO:DAILY_LOSS_HALT")

    def _reserve_genesis_buy_locked(self, intent_id, account, proposal, *,
                                    fee_budget=D(0), reconciled=False):
        """Noncommitting flat-genesis fixture seam, NOT runtime authorization.

        No loss observation is consumed here: an actual loss observation
        must be durably handled separately before speculative admission.
        The caller must own the serialized transaction and rollback failures.
        """
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if (not isinstance(intent_id, str) or not _ID.fullmatch(intent_id)
                or not isinstance(account, PaperAccount)
                or not isinstance(proposal, BuyProposal)
                or not _money(fee_budget) or reconciled is not True):
            raise ValueError("INVALID_OR_UNRECONCILED_INTENT")
        snapshot = self._snapshot()
        if snapshot.halted or self._guard_state()[0] != "CLEAR":
            raise ValueError("PAPER_BOOK_HALTED")
        if (snapshot.positions or snapshot.cash != snapshot.session_open_equity
                or not _money(account.equity, positive=True)
                or account.equity != snapshot.cash
                or type(account.day_pnl) is not D or account.day_pnl != D(0)
                or account.halted is not False):
            raise ValueError("GENESIS_FIXTURE_ACCOUNT_REQUIRED")
        before = self._raw_transaction_rows()
        result = self._reserve_buy_under_lock(
            intent_id, account, proposal, fee_budget, snapshot,
            persist_loss=False)
        rows = before[1]
        if not any(row[0] == intent_id for row in rows):
            row = (intent_id, proposal.symbol, int(proposal.quantity),
                   str(proposal.price), str(proposal.stop_price),
                   str(fee_budget), 0, "0", "OPEN")
            rows = tuple(sorted((*rows, row), key=lambda item: item[0]))
        expected = before[:1] + (rows,) + before[2:]
        if result is None or self._raw_transaction_rows() != expected:
            raise ValueError("BUY_RESERVATION_WRITE_MISMATCH")
        return result

    def _reserve_buy_under_lock(self, intent_id, account, proposal, fee_budget,
                                snapshot, *, persist_loss):
        """Common existing reservation checks; caller owns transaction."""
        if not self._db.in_transaction:
            raise ValueError("BOOK_TRANSACTION_REQUIRED")
        if snapshot.halted:
            raise ValueError("PAPER_BOOK_HALTED")
        if self._db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone():
            raise ValueError("BUY_AFTER_SELL_UNSUPPORTED")
        if (account.session_id != snapshot.session_id or
                account.session_open_equity != snapshot.session_open_equity or
                account.cash != snapshot.cash or account.halted):
            raise ValueError("UNRECONCILED_CASH_OR_SESSION")
        if not isinstance(proposal.symbol, str) or not _SYMBOL.fullmatch(proposal.symbol):
            raise ValueError("INVALID_SYMBOL")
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
            policy=self._policy,
        )
        if not guard.permitted:
            if guard.reason != "DAILY_LOSS_HALT":
                raise ValueError(f"RISK_VETO:{guard.reason}")
            # Crossing the 2% daily-loss limit is a one-way shutdown,
            # not merely a rejection of this particular proposal.
            # Commit the halt in the same transaction as the risk check;
            # raising inside _write() would roll back the shutdown.
            if not persist_loss:
                raise ValueError("RISK_VETO:DAILY_LOSS_HALT")
            self._persist_terminal_halt()
        else:
            # A maximum synthetic fee is potential loss at the stop.
            # The pre-trade guard checks price-to-stop risk alone, so
            # including this budget prevents a fee-only risk-cap bypass.
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    loss_with_fees = ((proposal.price - proposal.stop_price) *
                                      proposal.quantity + fee_budget)
                    maximum_loss = account.equity * self._policy.risk_per_trade_fraction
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
            if self._meta("halted") != "0":
                raise ValueError("ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH")
            return self._snapshot()

    def record_hypothetical_fill(self, intent_id: str, fill_id: str,
                                 qty: int, price: D, *, fee: D = D(0),
                                 expected_order=None):
        """Record an *invented offline simulation fill*, not a broker event.

        Terminal recovery supplies the ledger's immutable order identity.
        Validate it under the same write lock as the receipt, even on replay.
        This additional check never bypasses the halt or other book vetoes.
        """
        with self._validated_write(financial_mutation=True):
            return self._record_buy_fill_locked(
                intent_id, fill_id, qty, price, fee=fee,
                expected_order=expected_order)

    def _recover_terminal_buy_fill_batch(self, intent_id, fills, *, expected_order):
        """Atomically replay a terminal BUY's already matched receipts.

        Internal book operation: the manager checks ledger/venue identity.
        This does not attest venue truth, authorize dispatch, or bypass the
        permanent halt. A later receipt failure rolls back earlier receipts
        in this batch, including cash, reservation and position changes.
        """
        if not fills:
            raise ValueError("EMPTY_TERMINAL_BUY_RECEIPTS")
        with self._validated_write(financial_mutation=True):
            for fill in fills:
                self._record_buy_fill_locked(
                    intent_id, fill.fill_id, fill.qty, fill.price,
                    fee=fill.fee, expected_order=expected_order)
            return self._snapshot()

    def preflight_buy_fill_batch(self, intent_id, fills, *, expected_order):
        """Exercise the same BUY settlement checks in a rollback-only savepoint.

        No receipts or cash changes commit. This holds the book write lock
        only during preflight; it does not fence the later separate ledger
        and book writes, attest venue truth, or bypass the daily-loss halt.
        """
        if not fills:
            return
        with self._validated_write(financial_mutation=True):
            self._db.execute("SAVEPOINT buy_fill_preflight")
            try:
                for fill in fills:
                    self._record_buy_fill_locked(
                        intent_id, fill.fill_id, fill.qty, fill.price,
                        fee=fill.fee, expected_order=expected_order)
            finally:
                self._db.execute("ROLLBACK TO buy_fill_preflight")
                self._db.execute("RELEASE buy_fill_preflight")

    def _record_buy_fill_locked(self, intent_id, fill_id, qty, price, *,
                                fee, expected_order):
        """Shared settlement implementation; caller owns the write lock."""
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
        if self._meta("halted") == "1":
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
            "UPDATE book_meta SET value=? WHERE key='cash'",
            (str(cash_after),),
        )
        self._db.execute(
            "UPDATE buy_intents SET filled=?, fees_paid=?, status=? WHERE id=?",
            (filled + qty, str(updated_fees),
             "FILLED" if filled + qty == total else "OPEN", intent_id),
        )
        return self._snapshot()


    def _record_checked_buy_fill_locked(self, intent_id, fill_id, qty, price, *,
                                        fee, expected_order):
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
        result = self._record_buy_fill_locked(
            intent_id, fill_id, qty, price, fee=fee,
            expected_order=expected_order)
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

    def has_exact_sell_receipts(self, symbol, fills):
        """Read-only comparison of immutable local ledger SELL receipts.

        A missing receipt is not authorization to replay an old sale:
        intervening sales may change the cost-basis retirement sequence.
        This snapshot is not a cross-store lock or venue attestation.
        """
        with self._validated_write():
            for fill in fills:
                row = self._db.execute(
                    "SELECT symbol,qty,price,fee FROM hypothetical_sells WHERE id=?",
                    (fill.fill_id,)).fetchone()
                if (row is None or row[0] != symbol or row[1] != fill.qty
                        or _decimal(row[2]) != fill.price
                        or _decimal(row[3]) != fill.fee):
                    return False
            return True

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
        with self._validated_write(allow_terminal_halt=True,
                                   financial_mutation=True):
            return self._record_sell_fill_locked(
                fill_id, symbol, qty, price, fee=fee, allow_halted=allow_halted)

    def preflight_sell_fill_batch(self, fills, *, allow_halted=False):
        """Validate settlement and exact replay in a rollback-only savepoint.

        No cash or receipts commit. Like BUY preflight, this does not fence
        subsequent cross-store writes or establish venue history completeness.
        """
        if not fills:
            return
        with self._validated_write(financial_mutation=True):
            self._db.execute("SAVEPOINT sell_fill_preflight")
            try:
                for fill in fills:
                    self._record_sell_fill_locked(
                        fill.fill_id, fill.symbol, fill.qty, fill.price,
                        fee=fill.fee, allow_halted=allow_halted)
            finally:
                self._db.execute("ROLLBACK TO sell_fill_preflight")
                self._db.execute("RELEASE sell_fill_preflight")

    def _record_sell_fill_locked(self, fill_id, symbol, qty, price, *,
                                 fee, allow_halted):
        """Shared SELL accounting; caller owns the book write lock."""
        if (not isinstance(fill_id, str) or not _ID.fullmatch(fill_id)
                or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
                or not _integer_shares(qty)
                or type(price) is not D or not _money(price, positive=True)
                or type(fee) is not D or not _money(fee)
                or type(allow_halted) is not bool):
            raise ValueError("INVALID_SYNTHETIC_SELL")
        state = self._snapshot()
        halt_before = self._meta("halted")
        guard_before = self._guard_state()
        existing = self._db.execute(
            "SELECT symbol,qty,price,fee FROM hypothetical_sells WHERE id=?",
            (fill_id,)).fetchone()
        if existing:
            if (existing[0] != symbol or existing[1] != qty
                    or _decimal(existing[2]) != price
                    or _decimal(existing[3]) != fee):
                raise ValueError("CONFLICTING_SELL_FILL_ID")
            return self._halt_if_flat_loss(state)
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
            "UPDATE book_meta SET value=? WHERE key='cash'",
            (str(new_cash),))
        # Only the explicit cash-proven halt may change the safety state.
        # Check here as well as at commit: preflight rolls back its savepoint.
        if (self._meta("halted") != halt_before
                or self._guard_state() != guard_before):
            raise ValueError("ACCOUNTING_SAFETY_STATE_WRITE_MISMATCH")
        return self._halt_if_flat_loss(self._snapshot())

    def cancel_remaining(self, intent_id: str, *, expected_unfilled_order=None):
        """Release a hold; local rejection recovery supplies immutable identity.

        The optional identity check is atomic with release and forbids any
        recorded fill. Ordinary venue cancellation behavior is unchanged.
        """
        if not isinstance(intent_id, str) or not _ID.fullmatch(intent_id):
            raise ValueError("INVALID_INTENT_ID")
        with self._validated_write(financial_mutation=True):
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
            if row[0] == "OPEN":
                self._db.execute("UPDATE buy_intents SET status='CANCELLED' WHERE id=?", (intent_id,))
            return self._snapshot()
