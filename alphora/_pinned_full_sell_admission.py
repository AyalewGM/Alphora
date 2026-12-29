"""Restricted independently pinned revision-2 full SELL admission.

Persist a single CREATED order, capacity/share ownership and receipt on the
common writer; never dispatch or settle. The sole CREATED full SELL plus its
capacity row is the durable exclusive share obligation in this restricted
two-order catalog. All pins and the bounded synchronous observation must
come from an independent trusted owner, not a candidate store or request.
This is a synthetic accounting owner, not runtime authentication, market
mark provenance, protective LOSS exit, or operational OMS authorization.
"""
from decimal import Decimal as D, localcontext
from functools import partial

from ._financial_capacity_reservation import (
    _append_capacity_reservation_locked, _capacity_history_locked,
    _capacity_request_digest,
)
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_finalization import _finalize_committed_operation
from ._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
from ._financial_operation_registry import (
    _StagedCommitFence, _digest, _observe_after_pinned_prearm, _stage_expected,
)
from ._financial_preflight import (
    _checkpoint_evidence_locked, _reference_financial_catalog,
    _require_checkpoint_pin,
)
from ._full_sell_admission_predecessor import (
    _full_sell_admission_digest, _require_full_sell_predecessor_locked,
)
from ._local_full_buy import _local_settlement_scope
from ._scoped_financial_transaction import _scoped_financial_write
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import OrderLedger, _aware
from .reservations import OfflineReservations
from .risk import DEFAULT_RISK_POLICY
from .session_equity import SessionEquityCheckpoint, SessionEquityState

_ERROR = "PINNED_FULL_SELL_ADMISSION_UNVERIFIED"


def _require(ok):
    if not ok:
        raise ValueError(_ERROR)


def _sell_operation(expected_row, expected_catalog, expected, request_digest):
    _require(type(expected_row) is tuple and len(expected_row) == 14
             and type(expected_row[0]) is int and expected_row[0] == 1
             and type(expected_row[9]) is int and expected_row[9] == 2
             and expected_row[5] is None and expected_row[11:] == (None, None, 0)
             and expected_catalog is not None
             and _digest(expected) != _digest(expected_row[10]))
    _digest(request_digest)
    return dict(portfolio=expected_row[1], authority=expected_row[2],
                epoch=expected_row[4], store=expected_row[6], revision=2,
                prior=expected_row[10], operation="admit-sell")


def _admit_pinned_full_sell(registry, *, expected_row, expected_catalog, expected,
                            trusted_request_digest, trusted_sell_digest,
                            checkpoint_pin, venue_config, request, reservation,
                            now, observe, observation_deadline_ns, loss_token):
    """Commit a restricted full liquidation obligation, not a dispatch permit.

    The independent observation must attest current session, fresh mark,
    CLEAN reconciliation and no integrity/manual veto for the complete scope.
    Explicit financial LOSS is False; stale/unknown evidence is not True.
    This interface checks consistency, not the authenticity of that observer.
    A deadline-bearing fence and cooperating veto writers protect commit.
    Any uncertain outcome leaves quarantine; never retry admission blindly.
    """
    op = _sell_operation(expected_row, expected_catalog, expected, trusted_request_digest)
    _require(type(request) is dict and type(reservation) is dict
             and type(checkpoint_pin) is tuple and len(checkpoint_pin) == 2
             and type(checkpoint_pin[0]) is SessionEquityState
             and _aware(now) and callable(observe))
    request, reservation = request.copy(), reservation.copy()
    scope = request.get("scope")
    state = checkpoint_pin[0]
    _require(type(scope) is tuple and len(scope) == 5
             and scope[:3] == (op["portfolio"], op["authority"], op["epoch"])
             and scope[3] == state.session_id and not state.halted
             and state.permanent_veto_reason is None
             and request.get("prior") == op["prior"]
             and request.get("operation") == op["operation"]
             and _full_sell_admission_digest(**request) == _digest(trusted_sell_digest))
    _require(expected_catalog == _reference_financial_catalog(
        session_id=scope[3], venue_config=venue_config,
        checkpoint_opening_receipt=state.opening_receipt,
        receipt_bearing=True, capacity_bearing=True))
    _require(type(reservation.get("revision")) is int and reservation["revision"] == 2
             and (reservation.get("session"), reservation.get("policy"),
                  reservation.get("order"), reservation.get("attempt"),
                  reservation.get("shares"), reservation.get("admission_digest"))
             == (*scope[3:], request["sell_order"], request["attempt"],
                 request["shares"], trusted_sell_digest))
    identity = {k: op[k] for k in ("portfolio", "authority", "epoch", "prior", "operation")}
    _require(_capacity_request_digest(**identity, **reservation)
             == _digest(trusted_request_digest))
    enrollment = expected_row[:5] + expected_row[6:9]
    observation_scope = (expected_row, op["operation"], trusted_request_digest,
                         trusted_sell_digest, expected, scope, checkpoint_pin,
                         now, observation_deadline_ns)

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
    admissions = ((1, request["admission_request"]),)
    successor_admissions = admissions + ((3, trusted_request_digest),)
    with localcontext() as ctx:
        ctx.prec = 50
        limit = D(request["limit_cents"]) / D(100)
    with _open_enrolled_financial_connection(
            op["store"], device=expected_row[7], inode=expected_row[8]) as db:
        db.execute("PRAGMA busy_timeout=0")
        _require(db.execute("PRAGMA busy_timeout").fetchone() == (0,))
        book = OfflineReservations.__new__(OfflineReservations)
        book._db, book._policy = db, DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db, ledger._session = db, scope[3]
        venue = _LocalVenueLifecycle(db)
        checkpoint = SessionEquityCheckpoint(db)
        reads, tables = _local_settlement_scope(book, ledger, venue)
        # No book, venue, checkpoint or cursor writes are authorized here.
        tables["book"] = ()
        reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
        tables["session_checkpoint"] = ()
        reads["operation_receipt"] = lambda: _receipt_history_locked(db, expected_catalog)
        tables["operation_receipt"] = ("financial_operation_receipts_v1",)
        reads["capacity_reservation"] = lambda: _capacity_history_locked(db, expected_catalog)
        tables["capacity_reservation"] = ("financial_capacity_reservations_v1",)
        with _scoped_financial_write(
                db, reads, tables, commit_fence=fence,
                capacity_catalog=expected_catalog,
                capacity_admission_pins=(admissions, successor_admissions)) as tx:
            tx.require_at_commit(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            tx.check(partial(
                _require_full_sell_predecessor_locked, db, expected_catalog,
                venue_config=venue_config, trusted_request_digest=trusted_sell_digest,
                **request))
            original_book = tx.check(book._transaction_rows)
            original_venue = tx.check(venue.snapshot)
            original_capacity = tx.check(_capacity_history_locked, db, expected_catalog)
            original_receipts = tx.check(_receipt_history_locked, db, expected_catalog)
            buy = tx.check(ledger._order_row, request["buy_order"])
            tx.check(_require, buy.updated_at <= now)
            tx.apply("operation_receipt", partial(
                _append_receipt_locked, db, expected_catalog, **identity,
                revision=2, request_digest=trusted_request_digest))
            tx.apply("capacity_reservation", _append_capacity_reservation_locked,
                     db, expected_catalog, trusted_request_digest=trusted_request_digest,
                     **reservation)
            created = tx.apply("ledger", ledger._create_locked, request["sell_order"],
                               symbol=request["symbol"], side="SELL", qty=request["shares"],
                               limit_price=limit, stop_price=None, now=now)
            ledger_after = tx.check(ledger._transaction_rows)
            changes = db.total_changes

            def final_pair():
                receipts = _receipt_history_locked(db, expected_catalog)
                capacity = _capacity_history_locked(db, expected_catalog)
                open_orders = tuple(db.execute(
                    "SELECT client_order_id,side,qty,filled,status FROM main.orders "
                    "WHERE status NOT IN ('FILLED','CANCELLED','REJECTED')"))
                _require(db.total_changes == changes
                         and receipts[:-1] == original_receipts and len(receipts) == 3
                         and capacity[:-1] == original_capacity and len(capacity) == 2
                         and capacity[-1][:6] == (3, *scope[3:], request["sell_order"],
                                                  request["attempt"], request["shares"])
                         and open_orders == ((request["sell_order"], "SELL",
                                              request["shares"], 0, "CREATED"),)
                         and ledger._order_row(request["sell_order"]) == created
                         and ledger._order_row(request["buy_order"]) == buy
                         and ledger._transaction_rows() == ledger_after
                         and book._transaction_rows() == original_book
                         and venue.snapshot() == original_venue)

            tx.require_at_commit(final_pair)
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest, expected_enrollment=enrollment)
    return created, final


def _recover_pinned_full_sell_admission(registry, *, expected_row, expected_catalog,
                                        expected, trusted_request_digest, required_loss):
    """Finalize only the exact committed admission; never append or redispatch."""
    op = _sell_operation(expected_row, expected_catalog, expected, trusted_request_digest)
    return _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest,
        expected_enrollment=expected_row[:5] + expected_row[6:9],
        required_loss=required_loss)
