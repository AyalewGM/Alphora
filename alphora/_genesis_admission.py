"""Recovered, restricted book/ledger portion of #127 genesis admission.

One immutable synthetic BUY intent; no venue, runtime authority, settlement,
marks or rollover. Both components must use one exclusively owned connection.
Legacy writers must not be used with this fixture.
"""
from dataclasses import dataclass
import json
from decimal import Decimal as D, DecimalException, Inexact, localcontext

from ._financial_transaction import FinancialTransactionError
from ._scoped_financial_transaction import _scoped_financial_write
from .risk import BuyProposal, PaperAccount, INITIAL_EQUITY


@dataclass(frozen=True)
class _GenesisBuyIntent:
    order_id: str
    session_id: str
    policy_digest: str
    symbol: str
    qty: int
    price: D
    stop: D
    fee_budget: D


def _require(condition):
    if not condition:
        raise FinancialTransactionError("GENESIS_ADMISSION_MISMATCH")


def _bind(db, book, ledger, intent):
    _require(type(intent) is _GenesisBuyIntent and
             type(intent.qty) is int and intent.qty > 0 and
             all(type(x) is D and x.is_finite()
                 for x in (intent.price, intent.stop, intent.fee_budget)) and
             D(0) < intent.stop < intent.price and intent.fee_budget >= D(0) and
             book._db is db and ledger._db is db and
             book._meta("session_id") == ledger._session == intent.session_id and
             book._meta("risk_policy") == book._policy.fingerprint() == intent.policy_digest and
             all(name == "main" for _, name, _ in db.execute("PRAGMA database_list")))
    # Revalidate the same fee-inclusive hard caps on BOTH creation and
    # retry. There is exactly one cash-only genesis order, no holdings,
    # and no other pending exposure in the accepted fixture.
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            ctx.traps[Inexact] = True
            hold = intent.qty * intent.price + intent.fee_budget
            loss = intent.qty * (intent.price - intent.stop) + intent.fee_budget
            _require(hold <= INITIAL_EQUITY * book._policy.max_instrument_fraction
                     and hold <= INITIAL_EQUITY
                     and loss <= INITIAL_EQUITY * book._policy.risk_per_trade_fraction)
    except DecimalException as exc:
        raise FinancialTransactionError("GENESIS_ADMISSION_MISMATCH") from exc
    # Preserve the earlier #127 refusal to infer checkpoint-free authority.
    _require(db.execute(
        "SELECT 1 FROM main.sqlite_master "
        "WHERE lower(name) GLOB 'session_equity_*' "
        "OR lower(tbl_name) GLOB 'session_equity_*' "
        "OR lower(name) = 'book_equity_enrollment' "
        "OR lower(tbl_name) = 'book_equity_enrollment' LIMIT 1"
    ).fetchone() is None)
    state = book._snapshot()
    _require(not state.halted and not state.positions and
             state.cash == INITIAL_EQUITY and
             not db.execute("SELECT 1 FROM hypothetical_fills LIMIT 1").fetchone() and
             not db.execute("SELECT 1 FROM hypothetical_sells LIMIT 1").fetchone())


def _verify_genesis_pair(db, book, ledger, intent, now):
    """Check completeness and identity against the same immutable request."""
    return _verify_genesis_state(db, book, ledger, intent, now, sent=False)


def _verify_genesis_state(db, book, ledger, intent, now, *, sent):
    _bind(db, book, ledger, intent)
    ledger._verify()
    rows = db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
        "fees_paid,status FROM buy_intents"
    ).fetchall()
    _require(len(rows) == 1)
    ident, symbol, qty, price, stop, fee, filled, paid, status = rows[0]
    _require((ident, symbol, qty, D(price), D(stop), D(fee), filled,
              D(paid), status) ==
             (intent.order_id, intent.symbol, intent.qty, intent.price,
              intent.stop, intent.fee_budget, 0, D(0), "OPEN"))
    _require(db.execute("SELECT client_order_id FROM orders").fetchall() ==
             [(intent.order_id,)])
    order = ledger._order_row(intent.order_id)
    _require((order.symbol, order.side, order.qty, order.limit_price,
              order.stop_price, order.session_id, order.mode, order.order_type,
              order.time_in_force, order.status, order.filled,
              order.broker_order_id, order.terminal_reason) ==
             (intent.symbol, "BUY", intent.qty, intent.price, intent.stop,
              intent.session_id, "paper", "LIMIT", "DAY",
              "SENT" if sent else "CREATED", 0,
              None, None))
    _require(now >= order.updated_at >= order.created_at)
    if not sent:
        _require(order.updated_at == order.created_at)
    # Ledger replay has verified this event and its immutable order facts.
    # Require an original fee/policy/session witness, not just a matching
    # legacy pair or a caller's current claim. This is local consistency,
    # not authentication against coordinated rewriting of the hash chain.
    events = [json.loads(row[0]) for row in db.execute(
        "SELECT canonical FROM order_events ORDER BY sequence")]
    _require([event["kind"] for event in events] ==
             (["CREATED", "SENT"] if sent else ["CREATED"]))
    detail = events[0]["detail"]
    _require("genesis_fee_budget" in detail
             and D(detail["genesis_fee_budget"]) == intent.fee_budget
             and detail.get("genesis_policy") == intent.policy_digest
             and detail.get("genesis_session") == intent.session_id)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        hold = intent.qty * intent.price + intent.fee_budget
        available = INITIAL_EQUITY - hold
    state = book._snapshot()
    _require(state.reserved_cash == hold and state.available_cash == available
             and state.pending == ((intent.order_id, intent.symbol, intent.qty, hold),))
    return state, order


def _read_genesis_refusal_fixture(db, book, ledger, replay, intent, *, now,
                                  operation_id, expected_enrollment_digest):
    """Bind local refusal evidence to the exact SENT genesis BUY and hold.

    Caller must own the scoped transaction and pin enrollment independently.
    This deliberately accepts only a single, unfilled genesis BUY; it does
    not authenticate history, prove current venue/book reconciliation, or
    authorize a terminal transition or reservation release.
    """
    _require(db.in_transaction and book._db is db and ledger._db is db)
    _require(type(expected_enrollment_digest) is str and
             replay._risk_enrollment_digest() == expected_enrollment_digest)
    _, order = _verify_genesis_state(db, book, ledger, intent, now, sent=True)
    command = json.dumps(["dispatch", order.client_order_id, order.symbol,
                          order.side, order.qty, str(order.limit_price)],
                         separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return replay._read_terminal_dispatch_refusal_locked(db, operation_id, command)


def _admit_genesis_pair_fixture(db, book, ledger, intent, *, now):
    """Reserve and create together, or refuse; not dispatch authorization.

    Only an empty store or one exact CREATED/OPEN pair is eligible. No
    adoption of orphan state, no independent caller-supplied proposal, and
    no callbacks exposed to the caller inside this owner operation.
    """
    # Check identity before even constructing snapshots on foreign handles.
    _require(book._db is db and ledger._db is db)
    snapshots = {"book": book._transaction_rows,
                 "ledger": ledger._transaction_rows}
    tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                       "hypothetical_sells", "reconciliation_guard"),
              "ledger": ("orders", "order_events", "order_fills", "ledger_meta")}
    with _scoped_financial_write(db, snapshots, tables) as tx:
        tx.check(_bind, db, book, ledger, intent)
        ledger._validate_create(intent.order_id, intent.symbol, "BUY",
                                intent.qty, intent.price, intent.stop,
                                "DAY", now, "paper")
        counts = tx.check(lambda: (
            db.execute("SELECT COUNT(*) FROM buy_intents").fetchone()[0],
            db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]))
        if counts != (0, 0):
            # Both complete and exact, or reject. Never heal uncertain history.
            return tx.check(_verify_genesis_pair, db, book, ledger, intent, now)
        account = PaperAccount(INITIAL_EQUITY, INITIAL_EQUITY,
                               INITIAL_EQUITY, D(0), intent.session_id)
        proposal = BuyProposal(intent.symbol, D(intent.qty), intent.price, intent.stop)
        tx.apply("book", book._reserve_genesis_buy_locked, intent.order_id,
                 account, proposal, fee_budget=intent.fee_budget, reconciled=True)
        tx.apply("ledger", ledger._create_locked, intent.order_id,
                 symbol=intent.symbol, side="BUY", qty=intent.qty,
                 limit_price=intent.price, stop_price=intent.stop, now=now,
                 genesis_fee_budget=intent.fee_budget,
                 genesis_policy=intent.policy_digest)
        return tx.check(_verify_genesis_pair, db, book, ledger, intent, now)
