"""Single-order, flat-genesis integration seam, NOT a runtime authority.

All writes derive from one frozen intent. Only zero-fee, unguarded synthetic
replay is supported; no enrollment, marks, rollover, fills or legacy writer
exclusion. Caller pins are synthetic, not authenticated identity.
"""
from dataclasses import dataclass
from decimal import Decimal as D, localcontext, Inexact
import json

from ._financial_transaction import FinancialTransactionError, _financial_write
from .risk import BuyProposal, PaperAccount


@dataclass(frozen=True)
class _GenesisBuyIntent:
    order_id: str
    session_id: str
    policy_digest: str
    replay_enrollment: str
    symbol: str
    qty: int
    price: D
    stop: D

    def command(self):
        return json.dumps(["dispatch", self.order_id, self.symbol, "BUY",
                           self.qty, str(self.price)], separators=(",", ":"))


@dataclass(frozen=True)
class _GenesisRiskEvidence:
    """Explicit synthetic checkpoint/mark pin, never authenticated authority."""
    expected: object
    authority_id: str
    account_digest: str
    generation: int
    calendar: object
    calendar_digest: str
    observed_at: str
    mark: D
    source_receipt: str
    cost_intent_receipt: str

    def identity(self):
        return dict(authority_id=self.authority_id,
                    account_digest=self.account_digest, generation=self.generation)


def _require(condition):
    if not condition:
        raise FinancialTransactionError("GENESIS_ADMISSION_MISMATCH")


def _bind(db, book, ledger, replay, intent):
    _require(type(intent) is _GenesisBuyIntent and
             type(intent.qty) is int and intent.qty > 0 and
             type(intent.price) is D and type(intent.stop) is D and
             intent.price.is_finite() and intent.stop.is_finite() and
             D(0) < intent.stop < intent.price and
             book._db is db and ledger._db is db and
             book._session == ledger._session == intent.session_id and
             book._policy.fingerprint() == intent.policy_digest and
             replay._enrollment == intent.replay_enrollment and
             replay._fee == D(0) and replay._slippage == D(0) and
             replay._guarded_authority is None and
             all(name == "main" for _, name, _ in db.execute("PRAGMA database_list")))
    replay._require_transaction_binding(db)


def _verify_genesis_buy(db, book, ledger, replay, intent, *, historical=False,
                        cancelled=False, allow_loss_halt=False):
    """Read-only semantic check in the owner transaction, before commit."""
    _bind(db, book, ledger, replay, intent)
    state = book._snapshot()
    rows = db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
        "fees_paid,status FROM buy_intents").fetchall()
    _require(len(rows) == 1)
    ident, symbol, qty, price, stop, fee, filled, paid, status = rows[0]
    _require((ident, symbol, qty, D(price), D(stop), D(fee), filled,
              D(paid), status) ==
             (intent.order_id, intent.symbol, intent.qty, intent.price,
              intent.stop, D(0), 0, D(0), "CANCELLED" if cancelled else "OPEN"))
    order = ledger._select_one_locked(intent.order_id)
    _require(order is not None and db.execute("SELECT COUNT(*) FROM orders")
             .fetchone() == (1,))
    _require((order.symbol, order.side, order.qty, order.limit_price,
              order.stop_price, order.session_id, order.mode, order.order_type,
              order.time_in_force, order.status, order.filled) ==
             (intent.symbol, "BUY", intent.qty, intent.price, intent.stop,
              intent.session_id, "paper", "LIMIT", "DAY",
              "CANCELLED" if cancelled else "ACKED", 0))
    venue, n, _, _ = replay._rebuild_with_capacity(db)
    working = venue.order_by_client(intent.order_id)
    _require(n == (2 if cancelled else 1) and working is not None and
             len(venue.open_orders()) == (0 if cancelled else 1) and
             not venue.positions())
    _require((working.symbol, working.side, working.qty, working.limit_price,
              working.status, working.filled, working.broker_order_id) ==
             (intent.symbol, "BUY", intent.qty, intent.price,
              "CANCELLED" if cancelled else "ACCEPTED", 0,
              order.broker_order_id))
    history = db.execute("SELECT operation,command,receipt FROM events ORDER BY seq").fetchall()
    _require(len(history) == (2 if cancelled else 1) and history[0][:2] ==
             (intent.order_id, intent.command()))
    receipt = json.loads(history[0][2])
    _require(receipt.get("accepted") is True and
             receipt.get("broker_order_id") == order.broker_order_id)
    if cancelled:
        _require(history[1][:2] == ("cancel:" + intent.order_id,
                                    _cancel_command(order.broker_order_id)))
        cancellation = json.loads(history[1][2])
        _require(cancellation.get("status") == "CANCELLED" and
                 cancellation.get("broker_order_id") == order.broker_order_id)
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        hold = D(0) if cancelled else intent.qty * intent.price
        available = state.cash - hold
    venue_account = venue.account_snapshot()
    guard, _ = book._guard_state()
    _require((historical is True or
              (guard == "CLEAR" and (not state.halted or allow_loss_halt is True))) and
             not state.positions and
             state.cash == state.session_open_equity == venue_account.cash ==
             venue_account.equity == venue_account.session_open_equity and
             state.reserved_cash == venue_account.reserved_cash == hold and
             state.available_cash == venue_account.available_cash == available and
             state.pending == (() if cancelled else
                               ((intent.order_id, intent.symbol, intent.qty, hold),)))
    return receipt


def _checkpoint_schema_present(db):
    """Detect even a partial checkpoint enrollment without initializing TEMP."""
    # Match the reservation and legacy manager veto's entire marker family,
    # not only the currently recognized tables. An unknown or damaged
    # checkpoint object is not evidence that this is a checkpoint-free store.
    return db.execute(
        "SELECT 1 FROM main.sqlite_master "
        "WHERE lower(name) GLOB 'session_equity_*' "
        "OR lower(tbl_name) GLOB 'session_equity_*' "
        "OR lower(name) = 'book_equity_enrollment' "
        "OR lower(tbl_name) = 'book_equity_enrollment' LIMIT 1"
    ).fetchone() is not None


def _admit_genesis_buy_fixture(db, book, ledger, replay, intent, *, now,
                               expected_account=None, expected_reconciliation=None,
                               risk_evidence=None):
    """One synthetic intent, one owner; retry only without checkpoint schema.

    Manager certificate facts are caller-asserted; compare them to locked
    book and reconstructed venue state, not to another caller assertion.
    """
    snapshots = {"book": book._transaction_rows,
                 "ledger": ledger._transaction_rows,
                 "venue": lambda: replay._checkpoint_digest_in_transaction(db)}
    if risk_evidence is not None:
        from .session_equity_history import equity_epoch_snapshot
        _require(type(risk_evidence) is _GenesisRiskEvidence)
        snapshots["equity"] = lambda: equity_epoch_snapshot(
            db, **risk_evidence.identity())
    with _financial_write(db, snapshots) as tx:
        _bind(db, book, ledger, replay, intent)
        # The risk-free seam is only for stores without checkpoint schema.
        # Once any checkpoint component exists, omitting the synthetic pin
        # must not bypass persisted risk or halt evidence (including retries).
        if risk_evidence is None and _checkpoint_schema_present(db):
            raise FinancialTransactionError("GENESIS_RISK_EVIDENCE_REQUIRED")
        state = book._snapshot()
        account = PaperAccount(state.cash, state.session_open_equity,
                               state.cash, D(0), intent.session_id)
        if expected_account is not None:
            _require(type(expected_account) is PaperAccount and
                     expected_account == account)
        existing = ledger._select_one_locked(intent.order_id)
        venue, n, _, _ = replay._rebuild_with_capacity(db)
        if expected_reconciliation is not None:
            book_cash, venue_cash, open_count = expected_reconciliation
            actual_open = len(venue.open_orders())
            # A verified exact ACK retry may reuse its original pre-admission
            # certificate (zero orders) or a current one. No new order may
            # use a certificate with an inconsistent open-order count.
            _require(type(book_cash) is D and book_cash.is_finite() and
                     type(venue_cash) is D and venue_cash.is_finite() and
                     book_cash == state.cash and
                     venue_cash == venue.account_snapshot().cash == state.cash and
                     type(open_count) is int and
                     (open_count == actual_open or
                      (existing is not None and open_count == 0)))
        if existing is not None:
            # Never replay SENT, CREATED, terminal or ambiguous component state.
            # The immutable intent must match every already committed component.
            # No original risk pin is durably bound to this ACK. Even a
            # current nonhalted checkpoint cannot prove an exact admission
            # retry. Route recovery to the separate read-only inspector.
            if risk_evidence is not None:
                raise FinancialTransactionError("GENESIS_ACK_INSPECTION_REQUIRED")
            return _verify_genesis_buy(db, book, ledger, replay, intent)
        _require(n == 0 and db.execute("SELECT COUNT(*) FROM orders")
                 .fetchone() == (0,) and
                 db.execute("SELECT COUNT(*) FROM buy_intents").fetchone() == (0,))
        _require(not state.halted and not state.positions and
                 state.cash == state.session_open_equity)
        proposal = BuyProposal(intent.symbol, D(intent.qty), intent.price, intent.stop)
        if risk_evidence is not None:
            from .session_risk_binding import (
                canonical_mark_vector_receipt,
                revalidate_locked_book_enrolled_buy_inputs)
            ev = risk_evidence
            # The restricted fixture has one instrument and a pinned clock,
            # not authenticated external data or operational authority.
            _require(type(ev.mark) is D and ev.mark.is_finite() and
                     ev.mark == intent.price)
            marks = {intent.symbol: ev.mark}
            mark_receipt = canonical_mark_vector_receipt(
                session_id=intent.session_id, observed_at=ev.observed_at,
                source_receipt=ev.source_receipt, marks=marks)
            tx.check(revalidate_locked_book_enrolled_buy_inputs,
                db, ev.expected, **ev.identity(), reservation_book=book,
                account=account, proposal=proposal, marks=marks,
                source_receipt=ev.source_receipt, observed_at=ev.observed_at,
                effective_policy=book._policy,
                expected_policy_receipt=ev.expected.state.policy_receipt,
                expected_mark_receipt=mark_receipt, calendar=ev.calendar,
                expected_calendar_sha256=ev.calendar_digest,
                expected_venue_mic="XNYS", read_clock=lambda: now,
                order_id=intent.order_id,
                enrollment_digest=replay._risk_enrollment_digest(),
                fee_per_order=replay._fee, slippage_bps=replay._slippage,
                expected_cost_intent_receipt=ev.cost_intent_receipt)
        tx.apply("book", book._reserve_genesis_buy_locked, intent.order_id,
                 account, proposal, reconciled=True)
        tx.apply("ledger", ledger._create_locked, intent.order_id,
                 symbol=intent.symbol, side="BUY", qty=intent.qty,
                 limit_price=intent.price, stop_price=intent.stop, now=now)
        tx.apply("ledger", ledger._mark_sent_locked, intent.order_id,
                 now=now, require_dispatch_slot=True)
        receipt = tx.apply("venue", replay._execute_in_transaction, db,
                           intent.order_id, intent.command(), transition=False)
        _require(receipt.get("accepted") is True)
        tx.apply("ledger", ledger._mark_acked_locked, intent.order_id,
                 receipt["broker_order_id"], now=now)
        return _verify_genesis_buy(db, book, ledger, replay, intent)


@dataclass(frozen=True)
class _HistoricalGenesisAck:
    """Historical snapshot evidence, never an admission or settlement grant.

    A competing writer may commit a guard or halt while this WAL reader
    still observes the earlier snapshot. Expose no positive permission flag.
    """
    order_id: str
    broker_order_id: str
    guard_at_inspection: str
    book_halted_at_inspection: bool


@dataclass(frozen=True)
class _HistoricalGenesisCancellation:
    """Verified historical cancellation, never permission to mutate.

    A WAL snapshot may be stale by the time the caller receives it.
    """
    order_id: str
    broker_order_id: str
    guard_at_inspection: str
    book_halted_at_inspection: bool


def _inspect_genesis_fixture(db, book, ledger, replay, intent, *, cancelled):
    """Read one coherent historical snapshot, without a write or commit path."""
    if db.in_transaction:
        raise FinancialTransactionError("NESTED_FINANCIAL_TRANSACTION")
    db.execute("BEGIN")
    try:
        receipt = _verify_genesis_buy(db, book, ledger, replay, intent,
                                      historical=True, cancelled=cancelled)
        guard, _ = book._guard_state()
        halted = book._snapshot().halted
        evidence_type = (_HistoricalGenesisCancellation if cancelled
                         else _HistoricalGenesisAck)
        return evidence_type(intent.order_id, receipt["broker_order_id"],
                             guard, halted)
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")


def _inspect_genesis_ack_fixture(db, book, ledger, replay, intent):
    """Inspect exact existing ACK, even on halt; no permission to mutate."""
    return _inspect_genesis_fixture(db, book, ledger, replay, intent,
                                    cancelled=False)


def _inspect_genesis_cancel_fixture(db, book, ledger, replay, intent):
    """Inspect exact committed zero-fill cancellation, even on halt.

    Verify both replay events, terminal ledger and released accounting hold.
    Does not authorize protective cancellation, admission or settlement.
    """
    return _inspect_genesis_fixture(db, book, ledger, replay, intent,
                                    cancelled=True)


def _cancel_command(broker_order_id):
    return json.dumps(["cancel", broker_order_id], separators=(",", ":"))


def _release_genesis_hold_locked(db, book, order_id):
    """Exact status-only accounting mutation; owner handles rollback."""
    _require(db.in_transaction and book._db is db)
    before = book._raw_transaction_rows()
    _require(len(before[1]) == 1 and before[1][0][0] == order_id and
             before[1][0][-1] == "OPEN")
    expected = before[:1] + ((before[1][0][:-1] + ("CANCELLED",),),) + before[2:]
    written = db.execute("UPDATE buy_intents SET status='CANCELLED' WHERE id=?",
                         (order_id,))
    _require(written.rowcount == 1 and book._raw_transaction_rows() == expected)
    return book._snapshot()


def _cancel_genesis_buy_fixture(db, book, ledger, replay, order_id, *, now,
                                risk_evidence=None):
    """Atomic zero-fill genesis cancellation and read-only exact retry.

    Checkpoint-bearing fixtures require a current validated local snapshot;
    only the identity from the earlier synthetic pin is reused, not its
    revision or marks as authorization. A confirmed loss halt permits only
    release of this exact unfilled hold; quarantine still blocks mutation.
    No generic settlement or operational cancellation authority is implied.
    """
    from datetime import datetime
    _require(isinstance(now, datetime) and now.tzinfo is not None and
             now.utcoffset() is not None and type(order_id) is str and
             book._db is db and ledger._db is db)
    snapshots = {"book": book._transaction_rows,
                 "ledger": ledger._transaction_rows,
                 "venue": lambda: replay._checkpoint_digest_in_transaction(db)}
    def checkpoint_snapshot():
        if not _checkpoint_schema_present(db):
            _require(risk_evidence is None)
            return None
        _require(type(risk_evidence) is _GenesisRiskEvidence)
        from .session_equity_history import equity_epoch_snapshot
        current = equity_epoch_snapshot(db, **risk_evidence.identity())
        state = book._snapshot()
        _require(current.state.session_id == state.session_id and
                 current.state.opening_equity == state.session_open_equity and
                 current.state.policy.risk_policy() == book._policy)
        return current

    # Include the checkpoint in every cross-component write verification,
    # including the checkpoint-free case (unexpected enrollment is a veto).
    snapshots["equity"] = checkpoint_snapshot
    with _financial_write(db, snapshots) as tx:
        checkpoint = checkpoint_snapshot()
        allow_loss_halt = checkpoint is not None and checkpoint.state.halted
        view = ledger._select_one_locked(order_id)
        _require(view is not None and view.side == "BUY" and
                 view.status in ("ACKED", "CANCELLED") and view.filled == 0 and
                 now >= view.updated_at)
        intent = _GenesisBuyIntent(order_id, book._session,
                                   book._policy.fingerprint(), replay._enrollment,
                                   view.symbol, view.qty, view.limit_price,
                                   view.stop_price)
        if view.status == "CANCELLED":
            # A terminal retry is read-only, but still requires CLEAR and
            # the same validated current loss-halt exception as cancellation.
            _verify_genesis_buy(db, book, ledger, replay, intent, cancelled=True,
                                allow_loss_halt=allow_loss_halt)
            return view
        _verify_genesis_buy(db, book, ledger, replay, intent,
                            allow_loss_halt=allow_loss_halt)
        pending = tx.apply("ledger", ledger._transition, view, "CANCEL_PENDING",
                           now, kind="CANCEL_REQUESTED", detail={})
        receipt = tx.apply("venue", replay._execute_in_transaction, db,
                           "cancel:" + order_id, _cancel_command(view.broker_order_id),
                           transition=False)
        _require(receipt.get("status") == "CANCELLED" and
                 receipt.get("broker_order_id") == view.broker_order_id)
        terminal = tx.apply("ledger", ledger._transition, pending, "CANCELLED",
                            now, kind="CANCELLED", detail={"confirmed_absent": False})
        tx.apply("book", _release_genesis_hold_locked, db, book, order_id)
        _verify_genesis_buy(db, book, ledger, replay, intent, cancelled=True,
                            allow_loss_halt=allow_loss_halt)
        return terminal

def _verify_genesis_full_fill(db, book, ledger, replay, intent, *, command, at):
    """Verify a single zero-fee full fill against all three locked stores."""
    from dataclasses import asdict
    from .broker.bounded_local_replay import _encode

    _bind(db, book, ledger, replay, intent)
    order = ledger._select_one_locked(intent.order_id)
    _require(order is not None and db.execute("SELECT COUNT(*) FROM orders")
             .fetchone() == (1,))
    _require((order.symbol, order.side, order.qty, order.limit_price,
              order.stop_price, order.session_id, order.mode, order.order_type,
              order.time_in_force, order.status, order.filled, order.updated_at) ==
             (intent.symbol, "BUY", intent.qty, intent.price, intent.stop,
              intent.session_id, "paper", "LIMIT", "DAY", "FILLED", intent.qty, at))
    venue, n, _, _ = replay._rebuild_with_capacity(db)
    working = venue.order_by_client(intent.order_id)
    _require(n == 2 and working is not None and not venue.open_orders())
    _require((working.symbol, working.side, working.qty, working.limit_price,
              working.status, working.filled, working.broker_order_id) ==
             (intent.symbol, "BUY", intent.qty, intent.price,
              "FILLED", intent.qty, order.broker_order_id))
    fills = venue.fills(order.broker_order_id)
    _require(len(fills) == 1)
    fill = fills[0]
    mark = D(json.loads(command)[1][intent.symbol])
    _require((fill.client_order_id, fill.broker_order_id, fill.symbol, fill.side,
              fill.qty, fill.price, fill.fee, fill.occurred_at) ==
             (intent.order_id, order.broker_order_id, intent.symbol, "BUY",
              intent.qty, mark, D(0), at) and working.avg_fill_price == mark)
    history = db.execute(
        "SELECT operation,command,receipt FROM events ORDER BY seq").fetchall()
    _require(len(history) == 2 and history[0][:2] ==
             (intent.order_id, intent.command()) and history[1] ==
             ("fill:" + intent.order_id, command, _encode([asdict(fill)])))
    ack = json.loads(history[0][2])
    _require(ack.get("accepted") is True and
             ack.get("broker_order_id") == order.broker_order_id)
    ledger_fills = db.execute(
        "SELECT fill_id,client_order_id,qty,price,fee,occurred_at FROM order_fills"
    ).fetchall()
    _require(len(ledger_fills) == 1)
    entry = ledger._fill_view(ledger_fills[0])
    _require((entry.fill_id, entry.client_order_id, entry.qty, entry.price,
              entry.fee, entry.occurred_at) ==
             (fill.fill_id, intent.order_id, intent.qty, mark, D(0), at))
    rows = db.execute(
        "SELECT id,symbol,qty,limit_price,stop_price,fee_budget,filled,"
        "fees_paid,status FROM buy_intents").fetchall()
    _require(len(rows) == 1)
    ident, symbol, qty, limit, stop, fee, filled, paid, status = rows[0]
    _require((ident, symbol, qty, D(limit), D(stop), D(fee), filled,
              D(paid), status) ==
             (intent.order_id, intent.symbol, intent.qty, intent.price,
              intent.stop, D(0), intent.qty, D(0), "FILLED"))
    receipts = db.execute(
        "SELECT id,intent_id,qty,price,fee FROM hypothetical_fills").fetchall()
    _require(len(receipts) == 1 and receipts[0][:3] ==
             (fill.fill_id, intent.order_id, intent.qty) and
             D(receipts[0][3]) == mark and D(receipts[0][4]) == D(0))
    _require(db.execute("SELECT COUNT(*) FROM hypothetical_sells").fetchone() == (0,))
    state, account = book._snapshot(), venue.account_snapshot()
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.traps[Inexact] = True
        cost = intent.qty * mark
        cash = state.session_open_equity - cost
    positions = venue.positions()
    _require(not state.halted and book._guard_state()[0] == "CLEAR" and
             state.positions == ((intent.symbol, intent.qty, cost),) and
             len(positions) == 1 and
             (positions[0].symbol, positions[0].qty, positions[0].avg_price) ==
             (intent.symbol, intent.qty, mark) and not state.pending and
             state.cash == state.available_cash == account.cash ==
             account.available_cash == cash and
             state.reserved_cash == account.reserved_cash == D(0) and
             account.equity == account.session_open_equity == state.session_open_equity)
    return fill


def _settle_genesis_full_buy_fixture(db, book, ledger, replay, intent, *,
                                     mark=None, at, marks=None):
    """Disconnected, one full synthetic BUY fill; explicit fixture only.

    Only CLEAR, unhalted, zero-cost, single-order genesis is supported.
    No partial fills, external receipts, protective actions or new exposure
    after settlement. Exact retry checks the committed cross-store receipt.
    """
    from datetime import datetime, timezone
    from dataclasses import asdict
    from .broker.bounded_local_replay import _encode

    _require(type(at) is datetime and at.tzinfo is not None and
             at.utcoffset() is not None)
    at = at.astimezone(timezone.utc)
    # The manager supplies exactly one mark, not a caller-created intent.
    # Freeze the mapping before acquiring the writer; derive order identity
    # only after the owner has acquired its mandatory writer lock.
    if intent is None:
        _require(mark is None and type(marks) is dict and len(marks) == 1)
        marks = dict(marks)
        _require(len(marks) == 1 and all(type(k) is str and type(v) is D
                                         and v.is_finite() for k, v in marks.items()))
    else:
        _require(marks is None and type(mark) is D and mark.is_finite())
    snapshots = {"book": book._transaction_rows,
                 "ledger": ledger._transaction_rows,
                 "venue": lambda: replay._checkpoint_digest_in_transaction(db)}
    with _financial_write(db, snapshots) as tx:
        if intent is None:
            ids = db.execute("SELECT client_order_id FROM orders").fetchall()
            _require(len(ids) == 1)
            view = ledger._select_one_locked(ids[0][0])
            _require(view is not None and view.side == "BUY" and
                     view.status in ("ACKED", "FILLED") and
                     set(marks) == {view.symbol})
            intent = _GenesisBuyIntent(view.client_order_id, book._session,
                                       book._policy.fingerprint(), replay._enrollment,
                                       view.symbol, view.qty, view.limit_price,
                                       view.stop_price)
            mark = marks[view.symbol]
        _bind(db, book, ledger, replay, intent)
        command = _encode(["advance", {intent.symbol: str(mark)}, at.isoformat()])
        _require(intent.stop < mark <= intent.price and
                 mark == mark.quantize(D("0.01")) and
                 not book._snapshot().halted)
        order = ledger._select_one_locked(intent.order_id)
        _require(order is not None)
        if order.status == "FILLED":
            return _verify_genesis_full_fill(
                db, book, ledger, replay, intent, command=command, at=at)
        _require(order.status == "ACKED" and at >= order.updated_at)
        # A pinned admission is not authority to generate a later fill.
        # This fixture lacks a fresh checkpoint/mark settlement contract.
        # Refuse all new generation on checkpoint-bearing stores, including
        # malformed or partial enrollment, before any venue or book mutation.
        # The historical FILLED retry above does not generate a new receipt.
        if _checkpoint_schema_present(db):
            raise FinancialTransactionError("GENESIS_FILL_CHECKPOINT_UNSUPPORTED")
        _verify_genesis_buy(db, book, ledger, replay, intent)
        receipt = tx.apply("venue", replay._execute_in_transaction, db,
                           "fill:" + intent.order_id, command, transition=False)
        venue, _, _, _ = replay._rebuild_with_capacity(db)
        fills = venue.fills(order.broker_order_id)
        _require(len(fills) == 1)
        fill = fills[0]
        _require(receipt == json.loads(_encode([asdict(fill)])) and
                 (fill.client_order_id, fill.broker_order_id, fill.symbol,
                  fill.side, fill.qty, fill.price, fill.fee, fill.occurred_at) ==
                 (intent.order_id, order.broker_order_id, intent.symbol,
                  "BUY", intent.qty, mark, D(0), at))
        tx.apply("ledger", ledger._record_fill_locked, intent.order_id,
                 fill.fill_id, fill.qty, fill.price, fee=fill.fee,
                 occurred_at=fill.occurred_at, now=at)
        tx.apply("book", book._record_checked_buy_fill_locked, intent.order_id,
                 fill.fill_id, fill.qty, fill.price, fee=fill.fee,
                 expected_order=(intent.symbol, intent.qty, intent.price, intent.stop))
        return _verify_genesis_full_fill(
            db, book, ledger, replay, intent, command=command, at=at)

