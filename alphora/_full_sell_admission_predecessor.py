"""Restricted revision-2 full-SELL admission predecessor check.

Read-only prerequisite, not an admission owner, share reservation, dispatch
authority or recovery protocol. Independent enrollment, authentication and
same-writer successor checks are mandatory before any future integration.
Partial sales and competing reservations are deliberately unsupported.
"""
from decimal import Decimal as D

from ._financial_capacity_reservation import (
    _capacity_history_locked, _require_admission_participation_locked,
)
from ._financial_operation_receipt import _receipt_history_locked
from ._financial_operation_registry import _digest
from ._financial_preflight import (
    _financial_state_commitment_locked, _require_financial_snapshot_locked,
)
from ._independent_veto_prepare import _identity
from ._pinned_local_settlement import _require_reserved_venue_source_locked
from ._settlement_request_evidence import _hash, _MAX_EFFECTS
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import _ORDER_ID, _SYMBOL
from .reservations import OfflineReservations
from .risk import DEFAULT_RISK_POLICY
from .session_equity import SessionEquityCheckpoint

_ERROR = "PINNED_FULL_SELL_PREDECESSOR_UNVERIFIED"


def _require(ok):
    if not ok:
        raise ValueError(_ERROR)


def _full_sell_admission_digest(*, scope, prior, buy_order, sell_order,
                                attempt, operation, symbol, shares, basis_cents,
                                admission_request, settlement_request, source,
                                limit_cents, fee_cents):
    _require(type(scope) is tuple and len(scope) == 5
             and type(shares) is int and 0 < shares <= _MAX_EFFECTS
             and type(basis_cents) is int and 0 < basis_cents < 10**16
             and type(limit_cents) is int and 0 < limit_cents < 10**16
             and type(fee_cents) is int and 0 <= fee_cents < 10**16
             # This restricted full sale cannot incur a cash shortfall.
             and fee_cents <= shares * limit_cents < 10**16
             and type(source) is tuple and len(source) == 2
             and all(type(row) is tuple and len(row) == 7 for row in source))
    for value in (*scope, buy_order, sell_order, attempt, operation, symbol):
        _identity(value)
    _require(scope[0] != scope[1] and buy_order != sell_order
             and _ORDER_ID.fullmatch(buy_order) is not None
             and _ORDER_ID.fullmatch(sell_order) is not None
             and _SYMBOL.fullmatch(symbol) is not None)
    for value in (prior, admission_request, settlement_request):
        _digest(value)
    from ._settlement_effect_projection import _project_source
    _project_source(scope=scope, source=source)
    # V2 is intentionally not compatible with the incomplete V1 request.
    # Fixed LIMIT/DAY/paper, exact per-order fee, no stop or partial sales.
    return _hash(b"alphora-full-sell-admission-v2\0", (
        scope, 2, prior, "SELL", buy_order, sell_order, attempt, operation,
        symbol, shares, basis_cents, admission_request, settlement_request, source,
        "LIMIT", "DAY", "paper", None, limit_cents, fee_cents))


def _require_full_sell_predecessor_locked(db, catalog, *, venue_config,
                                          trusted_request_digest, **request):
    """Check independently pinned prior and complete first BUY on one writer.

    No writes, no new reservation, no permission even when the check passes.
    The eventual owner must invoke this before any receipt/DML and enforce
    exclusive durable share ownership again before COMMIT.
    """
    _require(db.in_transaction and _full_sell_admission_digest(**request)
             == _digest(trusted_request_digest))
    scope = request["scope"]
    session, policy = scope[3:]
    _require(_financial_state_commitment_locked(db, catalog) == request["prior"])
    _require_financial_snapshot_locked(
        db, catalog, session_id=session, venue_config=venue_config,
        settled_policy_revision=policy)
    receipts = _receipt_history_locked(db, catalog)
    rows = _capacity_history_locked(db, catalog)
    _require(len(receipts) == 2 and len(rows) == 1
             and all(row[1:4] == scope[:3] for row in receipts)
             and receipts[0][6] == request["admission_request"]
             and receipts[1][6] == request["settlement_request"]
             and request["operation"] not in {row[4] for row in receipts}
             and rows[0][:4] == (1, session, policy, request["buy_order"])
             and rows[0][4] != request["attempt"]
             and rows[0][5] == request["shares"])
    _require_admission_participation_locked(
        db, catalog, ((1, request["admission_request"]),))
    source = request["source"]
    _require(tuple(row[4] for row in source) == ("ACCEPTED", "FILLED")
             and all(row[2:4] == rows[0][3:5] for row in source))
    _require_reserved_venue_source_locked(
        db, _LocalVenueLifecycle(db), catalog, scope=scope, source=source,
        quantities=(request["shares"], request["shares"]))
    # No other orders, including CREATED/ambiguous SELLs, can be present.
    orders = tuple(db.execute(
        "SELECT client_order_id,symbol,side,status,qty,filled FROM main.orders LIMIT 2"))
    _require(orders == ((request["buy_order"], request["symbol"], "BUY",
                         "FILLED", request["shares"], request["shares"]),))
    book = OfflineReservations.__new__(OfflineReservations)
    book._db = db
    book._policy = DEFAULT_RISK_POLICY
    book._dispatch_fence_active = False
    state = book._snapshot()
    checkpoint = SessionEquityCheckpoint(db)._snapshot_in_transaction()
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec = 50
        basis = D(request["basis_cents"]) / D(100)
        fee = D(request["fee_cents"]) / D(100)
    # The exact fee is not a caller-selected risk parameter. The full
    # financial preflight above already verified this venue configuration
    # against the persisted immutable genesis configuration.
    _require(fee == venue_config.fee_per_order)
    _require(book._guard_state()[0] == "CLEAR" and not state.halted
             and checkpoint.session_id == session and not checkpoint.halted
             and checkpoint.permanent_veto_reason is None
             and not state.pending and state.reserved_cash == 0
             and state.positions == ((request["symbol"], request["shares"], basis),))
    return state.positions[0]
