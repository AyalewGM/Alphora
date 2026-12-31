"""Restricted second local synthetic settlement; no operational authority."""
from functools import partial

from ._financial_capacity_reservation import (
    _capacity_history_locked, _reserved_settlement_successor_digest,
)
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_finalization import _finalize_committed_operation
from ._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
from ._financial_operation_registry import (
    _StagedCommitFence, _digest, _observe_after_pinned_prearm, _stage_expected,
)
from ._financial_preflight import (
    _checkpoint_evidence_locked, _reference_financial_catalog, _require_checkpoint_pin,
)
from ._local_settlement_cursor import (
    _SettlementCursor, _cursor_settlement_scope, _apply_cursor_bound_full_fill_locked,
)
from ._pinned_local_settlement import (
    _ack_locked, _require_reserved_venue_predecessor_locked,
    _require_reserved_venue_source_locked,
)
from ._scoped_financial_transaction import _scoped_financial_write
from .broker._local_venue_lifecycle import _LocalVenueLifecycle, LIFECYCLE_TABLES
from .broker.base import FillEvent
from .orders import FillView, OrderLedger, _aware
from .reservations import OfflineReservations
from .risk import DEFAULT_RISK_POLICY
from .session_equity import SessionEquityCheckpoint, SessionEquityState


def _require(ok):
    if not ok:
        raise ValueError("PINNED_FULL_SELL_SETTLEMENT_UNVERIFIED")


def _operation(expected_row, expected_catalog, expected, trusted_request_digest):
    _require(type(expected_row) is tuple and len(expected_row) == 14
             and type(expected_row[0]) is int and expected_row[0] == 1
             and type(expected_row[9]) is int and expected_row[9] == 3
             and expected_row[5] is None and expected_row[11:] == (None, None, 0)
             and expected_catalog is not None
             and _digest(expected) != _digest(expected_row[10]))
    _digest(trusted_request_digest)
    return dict(portfolio=expected_row[1], authority=expected_row[2],
                epoch=expected_row[4], store=expected_row[6], revision=3,
                prior=expected_row[10], operation="settle-sell")


def _settle_pinned_full_sell(registry, *, expected_row, expected_catalog, expected,
                             trusted_request_digest, checkpoint_pin, venue_config,
                             evidence, fill, buy_fill, now, observe,
                             observation_deadline_ns, loss_token):
    """Atomically simulate one reserved full SELL, including economic posting.

    The independent owner must authenticate all pins and the current bounded
    observation. This does not supply that authority or any runtime caller.
    CLEAR only, no external dispatch, partial fills, release of reserved
    recovery headroom or session rollover. Never retry uncertain mutation.
    """
    op = _operation(expected_row, expected_catalog, expected, trusted_request_digest)
    _require(type(evidence) is dict and type(fill) is type(buy_fill) is FillView
             and type(checkpoint_pin) is tuple and len(checkpoint_pin) == 2
             and type(checkpoint_pin[0]) is SessionEquityState
             and _aware(now) and fill.occurred_at == now and buy_fill.occurred_at <= now
             and callable(observe))
    evidence = evidence.copy()
    _require(_reserved_settlement_successor_digest(**evidence) == trusted_request_digest)
    scope, state = evidence["scope"], checkpoint_pin[0]
    predecessor, successor = evidence["predecessor"], evidence["successor"]
    before, after = predecessor[0], successor[0]
    admissions = evidence["admission_pins"]
    _require(scope[:3] == (op["portfolio"], op["authority"], op["epoch"])
             and evidence["revision"] == 3 and evidence["prior"] == op["prior"]
             and scope[3] == state.session_id and not state.halted
             and state.permanent_veto_reason is None
             and venue_config.slippage_bps == 0 and fill.fee == venue_config.fee_per_order
             and tuple(pin[0] for pin in admissions) == (1, 3)
             and len(before) == 2 and len(after) == 4
             and tuple(row[4] for row in after) == ("ACCEPTED", "FILLED", "ACCEPTED", "FILLED")
             and before[0][2:4] == before[1][2:4] and after[2][2:4] == after[3][2:4]
             and before[0][2] != after[2][2]
             and before[0][2] == buy_fill.client_order_id and before[1][5] == buy_fill.fill_id
             and after[2][2] == fill.client_order_id and after[3][5] == fill.fill_id
             and buy_fill.qty == fill.qty and fill.fill_id != buy_fill.fill_id
             and predecessor[1] == (fill.qty,) * 2 and successor[1] == (fill.qty,) * 4
             and predecessor[2] == ((after[2][2], after[2][3], fill.qty),)
             and successor[2] == ())
    _require(expected_catalog == _reference_financial_catalog(
        session_id=scope[3], venue_config=venue_config,
        checkpoint_opening_receipt=state.opening_receipt,
        receipt_bearing=True, capacity_bearing=True))
    enrollment = expected_row[:5] + expected_row[6:9]
    observation_scope = (expected_row, op["operation"], trusted_request_digest,
                         expected, scope, checkpoint_pin, now, observation_deadline_ns)

    def observe_scope():
        result = observe(observation_scope)
        if (type(result) is not tuple or len(result) != 2
                or result[0] != observation_scope or type(result[1]) is not bool):
            return None
        return result[1]

    _observe_after_pinned_prearm(
        registry, expected_row=expected_row, expected_catalog=expected_catalog,
        operation=op["operation"], loss_token=loss_token, observe=observe_scope,
        deadline_ns=observation_deadline_ns)
    _stage_expected(registry, **op, expected=expected, expected_enrollment=enrollment)
    fence = _StagedCommitFence(
        registry, **op, expected=expected, expected_catalog=expected_catalog,
        trusted_request_digest=trusted_request_digest, expected_enrollment=enrollment,
        observation_deadline_ns=observation_deadline_ns)
    with _open_enrolled_financial_connection(
            op["store"], device=expected_row[7], inode=expected_row[8]) as db:
        db.execute("PRAGMA busy_timeout=0")
        _require(db.execute("PRAGMA busy_timeout").fetchone() == (0,))
        book = OfflineReservations.__new__(OfflineReservations)
        book._db, book._policy = db, DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db, ledger._session = db, scope[3]
        venue, cursor = _LocalVenueLifecycle(db), _SettlementCursor(db)
        checkpoint = SessionEquityCheckpoint(db)
        reads, tables = _cursor_settlement_scope(book, ledger, venue, cursor)
        tables["venue"] = LIFECYCLE_TABLES
        reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
        tables["session_checkpoint"] = ()
        reads["operation_receipt"] = lambda: _receipt_history_locked(db, expected_catalog)
        tables["operation_receipt"] = ("financial_operation_receipts_v1",)
        reads["capacity_reservation"] = lambda: _capacity_history_locked(db, expected_catalog)
        tables["capacity_reservation"] = ()
        with _scoped_financial_write(
                db, reads, tables, commit_fence=fence,
                capacity_catalog=expected_catalog,
                capacity_admission_pins=(admissions, admissions)) as tx:
            tx.require_at_commit(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            tx.check(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            envelopes, capacity = tx.check(
                _require_reserved_venue_predecessor_locked, db, venue, expected_catalog,
                trusted_request_digest=trusted_request_digest, **evidence)
            tx.check(_require, envelopes == ((fill.qty + 1, fill.qty), (0, 0))
                     and len(capacity) == 2)
            order = tx.check(ledger._order_row, fill.client_order_id)
            bought = tx.check(ledger._order_row, buy_fill.client_order_id)
            initial = tx.check(book._snapshot)
            guard = tx.check(book._guard_state)
            tx.check(_require, guard[0] == "CLEAR" and not initial.halted
                     and order.side == "SELL" and order.status == "CREATED"
                     and order.filled == 0 and order.broker_order_id is None
                     and order.qty == fill.qty and order.limit_price == fill.price
                     and order.created_at <= now and bought.status == "FILLED"
                     and bought.side == "BUY" and bought.symbol == order.symbol
                     and bought.qty == order.qty and not initial.pending
                     and not initial.reserved_cash and len(initial.positions) == 1
                     and initial.positions[0][:2] == (order.symbol, order.qty))
            tx.apply("operation_receipt", partial(
                _append_receipt_locked, db, expected_catalog,
                portfolio=op["portfolio"], authority=op["authority"], epoch=op["epoch"],
                revision=3, prior=op["prior"], operation=op["operation"],
                request_digest=trusted_request_digest))
            tx.apply("ledger", ledger._mark_sent_locked, order.client_order_id,
                     now=now, require_dispatch_slot=True)
            binding = tx.apply(
                "venue", venue.accept, event_id=after[2][1],
                client_order_id=order.client_order_id, session_id=scope[3],
                policy_revision=scope[4], symbol=order.symbol, side="SELL",
                quantity=order.qty, limit_price=order.limit_price, at=now)
            tx.apply("ledger", _ack_locked, ledger, order.client_order_id,
                     binding.broker_order_id, now)
            event = FillEvent(fill.fill_id, binding.broker_order_id,
                              order.client_order_id, order.symbol, "SELL",
                              fill.qty, fill.price, fill.fee, now)
            tx.check(_require, tx.apply("venue", venue.terminate, binding,
                     event_id=after[3][1], kind="FILLED", at=now, fill=event))
            tx.require_at_commit(
                _require_reserved_venue_source_locked, db, venue, expected_catalog,
                scope=scope, source=after, quantities=successor[1])
            tx._tables["venue"] = frozenset()
            result, snapshot = _apply_cursor_bound_full_fill_locked(
                tx, book, ledger, venue, cursor, order.client_order_id,
                terminal_event_id=after[3][1], expected_session=scope[3],
                expected_policy_revision=scope[4], expected_receipt=fill, now=now,
                buy_order_id=bought.client_order_id, buy_terminal_event_id=before[1][1],
                expected_buy_receipt=buy_fill)
            tx.require_at_commit(lambda: _require(
                _capacity_history_locked(db, expected_catalog) == capacity
                and ledger._order_row(order.client_order_id) == result
                and ledger._order_row(bought.client_order_id) == bought
                and book._snapshot() == snapshot and result.status == "FILLED"
                and result.filled == order.qty and not snapshot.positions
                and not snapshot.pending and not snapshot.reserved_cash
                and not snapshot.halted))
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest, expected_enrollment=enrollment)
    return result, snapshot, final


def _recover_pinned_full_sell_settlement(registry, *, expected_row, expected_catalog,
                                         expected, trusted_request_digest, required_loss):
    """Finalize exact committed successor, never synthesize or repost a fill."""
    op = _operation(expected_row, expected_catalog, expected, trusted_request_digest)
    return _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest,
        expected_enrollment=expected_row[:5] + expected_row[6:9],
        required_loss=required_loss)
