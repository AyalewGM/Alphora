"""Restricted, independently pinned first synthetic BUY settlement.

No operational caller, authentication provider, venue adapter, market data,
dispatch, or multi-session support. This commits a single CLEAR-state local
lifecycle and its financial effects; incurred external fills under LOSS are
a different recovery contract. The caller must independently authenticate
all pins. Never retry a failed mutation or derive authorization from a store.
"""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from datetime import timezone
from functools import partial

from ._financial_capacity_reservation import (
    _capacity_history_locked, _first_full_buy_settlement_request_digest,
    _require_staged_first_full_buy_settlement_locked,
)
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_finalization import _finalize_committed_operation
from ._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked, _receipt_row
from ._financial_operation_registry import (
    _StagedCommitFence, _digest, _prearm_pinned_operation, _stage_expected,
    _read, _require_enrollment, _store,
)
from ._financial_preflight import (
    _checkpoint_evidence_locked, _reference_financial_catalog,
    _financial_state_commitment_locked,
    _require_checkpoint_pin, _require_financial_snapshot_locked,
    _require_provisional_checkpoint_genesis,
)
from ._independent_veto_prepare import _identity, _open
from ._local_settlement_cursor import (
    _SettlementCursor, _cursor_settlement_scope, _apply_cursor_bound_full_fill_locked,
)
from ._scoped_financial_transaction import _scoped_financial_write
from ._settlement_request_evidence import _hash
from .broker._local_venue_lifecycle import _LocalVenueLifecycle, LIFECYCLE_TABLES
from .broker.base import FillEvent
from .orders import FillView, OrderLedger, _aware
from .reservations import OfflineReservations
from .risk import DEFAULT_RISK_POLICY, INITIAL_EQUITY
from .session_equity import SessionEquityCheckpoint, SessionEquityState

_ERROR = "PINNED_FIRST_SETTLEMENT_UNVERIFIED"


def _require(condition):
    if not condition:
        raise ValueError(_ERROR)


def _reserved_venue_source_locked(db, venue, expected_catalog, *, scope):
    """Derive full-fill source evidence from actual reserved venue rows.

    The common owner must authenticate the predecessor commitment and
    enrollment independently; this projection does not authenticate a store.
    It does not accept partial fills, cancellations, or cross-session history.
    Preserve the existing first-settlement wire hashes for compatibility.
    No venue mutation, financial posting, or capacity release occurs here.
    """
    from ._local_settlement_cursor import _receipt_instant
    from .broker._local_venue_lifecycle import _full_fill_digest
    from ._settlement_effect_projection import _project_source

    _require(db.in_transaction and type(venue) is _LocalVenueLifecycle
             and venue._db is db and type(scope) is tuple and len(scope) == 5)
    reservations = _capacity_history_locked(db, expected_catalog)
    _require(all(row[1:3] == scope[3:] for row in reservations))
    reserved = {row[3]: (row[4], row[5]) for row in reservations}
    orders, fills, events = venue.snapshot()
    by_order = {row[0]: row for row in orders}
    by_fill = {row[0]: row for row in fills}
    _require(len(by_order) == len(orders) and len(by_fill) == len(fills))
    accepted, terminal, seen_fills = {}, set(), set()
    source, quantities = [], []
    for sequence, event in enumerate(events, 1):
        seq, event_id, broker, kind, at, fill_id, digest = event
        binding = by_order.get(broker)
        _require(type(seq) is int and seq == sequence and binding is not None
                 and broker not in terminal and binding[2:4] == scope[3:])
        order_id = binding[1]
        reservation = reserved.get(order_id)
        _require(reservation is not None and reservation[1] == binding[6])
        attempt, qty = reservation
        instant = _receipt_instant(at)
        if kind == "ACCEPTED":
            _require(broker not in accepted and broker == f"paper-{seq:08d}"
                     and fill_id is None and digest is None)
            accepted[broker] = event
            payload = _hash(b"alphora-first-buy-acceptance-v1", (binding, event))
        else:
            first = accepted.get(broker)
            fill = by_fill.get(fill_id)
            _require(kind == "FILLED" and first is not None and fill is not None
                     and fill_id not in seen_fills
                     and fill[1:8] == binding[:7]
                     and fill[11] == 1
                     and _receipt_instant(fill[10]) == instant
                     and instant >= _receipt_instant(first[4])
                     and digest == _full_fill_digest(fill))
            seen_fills.add(fill_id)
            terminal.add(broker)
            payload = _hash(b"alphora-first-buy-fill-v1",
                            (binding, first, fill, event))
        source.append((seq, event_id, order_id, attempt, kind, fill_id, payload))
        quantities.append(qty)
    _require(set(accepted) == set(by_order) and seen_fills == set(by_fill))
    source = tuple(source)
    _project_source(scope=scope, source=source)
    return source, tuple(quantities)


def _require_reserved_venue_source_locked(
        db, venue, expected_catalog, *, scope, source, quantities):
    """Reject re-pinned caller evidence that differs from the actual source."""
    _require(_reserved_venue_source_locked(db, venue, expected_catalog, scope=scope)
             == (source, quantities))


def _require_reserved_venue_predecessor_locked(
        db, venue, expected_catalog, *, trusted_request_digest, scope,
        revision, prior, admission_pins, predecessor, successor):
    """Bind a typed settlement request to the actual pre-mutation venue.

    Use before any successor receipt or venue DML in the protected owner.
    Pins still require independent authentication and a final successor
    source comparison under the same transaction. This is a read-only
    prerequisite, not authorization to post or release capacity.
    """
    from ._financial_capacity_reservation import (
        _require_reserved_settlement_successor_locked,
    )
    result = _require_reserved_settlement_successor_locked(
        db, expected_catalog, trusted_request_digest=trusted_request_digest,
        scope=scope, revision=revision, prior=prior,
        admission_pins=admission_pins, predecessor=predecessor,
        successor=successor)
    _require_reserved_venue_source_locked(
        db, venue, expected_catalog, scope=scope,
        source=predecessor[0], quantities=predecessor[1])
    return result


def _ack_locked(ledger, order_id, venue_id, now):
    """Checked provisional ACK, after the owner has accepted the local binding."""
    ledger._verify()
    view = ledger._order_row(order_id)
    _require(view.status == "SENT" and view.broker_order_id is None)
    before = ledger._capture_unchanged_rows(order_id)
    detail = {"broker_order_id": venue_id}
    result = ledger._transition(view, "ACKED", now, kind="ACKED", detail=detail,
                                broker_order_id=venue_id, set_broker=True)
    _require(result == replace(view, status="ACKED", broker_order_id=venue_id,
                               updated_at=now.astimezone(timezone.utc)))
    ledger._verify_unchanged_rows(order_id, before, "ACKED", detail, now)
    ledger._verify()
    return result


def _operation_identity(expected_row, expected, expected_catalog, request):
    _require(type(expected_row) is tuple and len(expected_row) == 14
             and type(expected_row[0]) is int and expected_row[0] == 1
             and type(expected_row[9]) is int and expected_row[9] == 1
             and expected_row[5] is None and expected_row[11:] == (None, None, 0)
             and expected_catalog is not None and _digest(expected) != _digest(expected_row[10]))
    _digest(request)
    return dict(portfolio=expected_row[1], authority=expected_row[2],
                epoch=expected_row[4], store=expected_row[6], revision=1,
                prior=expected_row[10], operation="settle")


def _settle_pinned_first_buy(registry, *, expected_row, expected_catalog,
                             expected, trusted_request_digest, checkpoint_pin,
                             venue_config, evidence, fill, now):
    """One fixed typed synthetic settlement; never expose a transaction callback.

    Only the first full BUY at its limit with zero configured slippage is
    supported. The checkpoint remains immutable (no synthetic mark authority).
    No second admission or subsequent lifecycle is enabled by this operation.
    On any exception after prearm, quarantine PENDING; never blindly retry.
    """
    op = _operation_identity(expected_row, expected, expected_catalog,
                             trusted_request_digest)
    _require(type(evidence) is dict and type(fill) is FillView
             and type(checkpoint_pin) is tuple and len(checkpoint_pin) == 2
             and type(checkpoint_pin[0]) is SessionEquityState
             and _aware(now) and fill.occurred_at == now)
    evidence = evidence.copy()
    scope = evidence.get("scope")
    state = checkpoint_pin[0]
    _require(type(scope) is tuple and len(scope) == 5
             and scope[:3] == (op["portfolio"], op["authority"], op["epoch"])
             and evidence.get("prior") == op["prior"] and evidence.get("revision") == 1
             and scope[3] == state.session_id and state.revision == 0
             and state.opening_equity == state.last_equity == INITIAL_EQUITY
             and not state.halted and venue_config.slippage_bps == 0
             and fill.fee == venue_config.fee_per_order)
    _require(expected_catalog == _reference_financial_catalog(
        session_id=scope[3], venue_config=venue_config,
        checkpoint_opening_receipt=state.opening_receipt,
        receipt_bearing=True, capacity_bearing=True))
    _require(_first_full_buy_settlement_request_digest(operation="settle", **evidence)
             == trusted_request_digest)
    source = evidence["source"]
    order_id, attempt = source[0][2:4]
    _require(fill.client_order_id == order_id and fill.fill_id == source[1][5]
             and fill.qty == evidence["quantities"][0])
    admission = ((1, evidence["trusted_admission_request"]),)
    enrollment = expected_row[:5] + expected_row[6:9]
    _prearm_pinned_operation(registry, expected_row=expected_row,
                             expected_catalog=expected_catalog, operation="settle")
    _stage_expected(registry, **op, expected=expected, expected_enrollment=enrollment)
    fence = _StagedCommitFence(registry, **op, expected=expected,
                               expected_catalog=expected_catalog,
                               trusted_request_digest=trusted_request_digest,
                               expected_enrollment=enrollment)
    with _open_enrolled_financial_connection(
            op["store"], device=expected_row[7], inode=expected_row[8]) as db:
        book = OfflineReservations.__new__(OfflineReservations)
        book._db, book._policy = db, DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db, ledger._session = db, scope[3]
        venue, cursor = _LocalVenueLifecycle(db), _SettlementCursor(db)
        checkpoint = SessionEquityCheckpoint(db)
        reads, tables = _cursor_settlement_scope(book, ledger, venue, cursor)
        # This fixed owner alone registers venue writes, then narrows its
        # own scope back to the canonical posting helper's read-only venue.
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
                capacity_admission_pins=(admission, admission)) as tx:
            tx.check(_require_financial_snapshot_locked, db, expected_catalog,
                     session_id=scope[3], venue_config=venue_config,
                     settled_policy_revision=scope[4])
            tx.check(_require_provisional_checkpoint_genesis, db,
                     session_id=scope[3], opening_receipt=state.opening_receipt)
            tx.require_at_commit(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            original_capacity = tx.check(
                _require_staged_first_full_buy_settlement_locked,
                db, expected_catalog, fence=fence,
                trusted_request_digest=trusted_request_digest, **evidence)
            old = tx.check(ledger._order_row, order_id)
            initial = tx.check(book._snapshot)
            tx.check(_require, not initial.halted and old.created_at <= now
                     and old.qty == fill.qty and old.limit_price == fill.price)
            tx.apply("operation_receipt", partial(
                _append_receipt_locked, db, expected_catalog,
                portfolio=op["portfolio"], authority=op["authority"], epoch=op["epoch"],
                revision=1, prior=op["prior"], operation="settle",
                request_digest=trusted_request_digest))
            tx.apply("ledger", ledger._mark_sent_locked, order_id, now=now,
                     require_dispatch_slot=True)
            binding = tx.apply(
                "venue", venue.accept, event_id=source[0][1], client_order_id=order_id,
                session_id=scope[3], policy_revision=scope[4], symbol=old.symbol,
                side="BUY", quantity=old.qty, limit_price=old.limit_price, at=now)
            tx.apply("ledger", _ack_locked, ledger, order_id, binding.broker_order_id, now)
            event = FillEvent(fill.fill_id, binding.broker_order_id, order_id, old.symbol,
                              "BUY", fill.qty, fill.price, fill.fee, now)
            tx.check(_require, tx.apply("venue", venue.terminate, binding,
                                       event_id=source[1][1], kind="FILLED", at=now, fill=event))
            tx.require_at_commit(
                _require_reserved_venue_source_locked, db, venue, expected_catalog,
                scope=scope, source=source, quantities=evidence["quantities"])
            # No subsequent venue mutation is possible through the registered
            # component. The fixed posting primitive retains its exact scope test.
            tx._tables["venue"] = frozenset()
            result, snapshot = _apply_cursor_bound_full_fill_locked(
                tx, book, ledger, venue, cursor, order_id,
                terminal_event_id=source[1][1], expected_session=scope[3],
                expected_policy_revision=scope[4], expected_receipt=fill, now=now)
            tx.require_at_commit(lambda: _require(
                _capacity_history_locked(db, expected_catalog) == original_capacity
                and ledger._order_row(order_id) == result and book._snapshot() == snapshot
                and result.status == "FILLED" and result.filled == old.qty
                and not snapshot.halted and not snapshot.pending and not snapshot.reserved_cash))
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest, expected_enrollment=enrollment)
    return result, snapshot, final


def _recover_pinned_first_buy_settlement(registry, *, expected_row, expected_catalog,
                                         expected, trusted_request_digest, required_loss):
    """Finalize the exact committed successor without replaying its financial effects."""
    op = _operation_identity(expected_row, expected, expected_catalog, trusted_request_digest)
    return _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest,
        expected_enrollment=expected_row[:5] + expected_row[6:9],
        required_loss=required_loss)


def _classify_pinned_first_buy_settlement(
        registry, *, expected_row, expected_catalog, expected,
        trusted_request_digest, required_loss):
    """Read-only classification of a staged, interrupted first BUY.

    Every pin, including registry location and LOSS evidence, must come
    from independent trusted evidence. No authentication provider is
    implemented here. None for required_loss means only that no durable
    token is expected in this observation; it is NOT proof of CLEAR or
    absence of an observed-but-unpublished LOSS. Never authorize admission,
    retry, reset, or even registry finalization from this report alone.
    Finalization must independently reverify the exact successor.
    """
    op = _operation_identity(expected_row, expected, expected_catalog,
                             trusted_request_digest)
    identity = (op["portfolio"], op["authority"], op["epoch"])
    enrollment = expected_row[:5] + expected_row[6:9]
    receipt = _receipt_row(
        **{k: v for k, v in op.items() if k != "store"},
        request_digest=trusted_request_digest)
    if required_loss is not None:
        required_loss = _identity(required_loss)
    registry = Path(registry).absolute()
    store = Path(op["store"])
    _require(registry.resolve(strict=True) == registry
             and store.resolve(strict=True) == store
             and not store.samefile(registry))
    pending = (1, op["prior"], "settle", expected)
    finalized = (2, expected, None, None, 0)
    # Use the original enrollment to open the financial store; acquire
    # locks in financial -> registry order, without either store's DML.
    with _open_enrolled_financial_connection(
            str(store), device=expected_row[7], inode=expected_row[8]) as financial:
        financial.execute("BEGIN IMMEDIATE")
        observed = _financial_state_commitment_locked(financial, expected_catalog)
        history = _receipt_history_locked(financial, expected_catalog)
        _require(all(row[1:4] == identity for row in history))
        _require(not financial.execute("PRAGMA main.foreign_key_check").fetchall()
                 and financial.execute("PRAGMA main.integrity_check").fetchall() == [("ok",)])
        with closing(_open(registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = _read(db, identity)
            _require_enrollment(row, enrollment)
            _store(registry, row, store)
            _require(row[5] == required_loss)
            if (row[9:13] == pending and observed == op["prior"]
                    and len(history) == 1):
                # No successor receipt exists: the request itself cannot
                # be confirmed on the financial side. Keep PENDING intact.
                return "QUARANTINED_PREDECESSOR", row
            if observed == expected and len(history) == 2 and history[-1] == receipt:
                if row[9:] == (*pending, 1):
                    return "COMMITTED_SUCCESSOR_PENDING", row
                if row[9:] == finalized:
                    return "FINALIZED_SUCCESSOR", row
            raise ValueError(_ERROR)


def _incurred_first_buy_request_digest(**evidence):
    """Separate an existing-receipt request from proposed synthetic execution.

    The caller must retain this pin independently of candidate stores.
    The digest is consistency evidence only, never authorization to post.
    """
    typed = _first_full_buy_settlement_request_digest(operation="settle", **evidence)
    return _hash(b"alphora-incurred-first-buy-request-v1", (typed,))


def _require_incurred_first_buy_predecessor_locked(
        db, book, ledger, venue, expected_catalog, *, trusted_request_digest,
        expected_receipt, **evidence):
    """Verify one already-observed full BUY, without synthesizing any events.

    This is a read-only prerequisite for a future protected settlement owner.
    Require an independently pinned exact predecessor, source and capacity;
    do not use the candidate store to mint those pins. No registry transition,
    LOSS override, dispatch, settlement, or replay is authorized here.
    """
    from ._financial_capacity_reservation import (
        _require_admission_participation_locked,
        _require_capacity_participation_locked,
        _require_reserved_capacity_locked,
        _require_settlement_reservation_coverage_locked,
    )
    from ._local_fill_evidence import _read_lifecycle_full_fill_locked
    from ._local_full_buy import _paired_buy_state
    from ._local_settlement_cursor import _verify_posted_ids

    _require(db.in_transaction and type(book) is OfflineReservations
             and type(ledger) is OrderLedger and type(venue) is _LocalVenueLifecycle
             and book._db is ledger._db is venue._db is db
             and type(expected_receipt) is FillView
             and _incurred_first_buy_request_digest(**evidence)
             == _digest(trusted_request_digest))
    scope, source = evidence["scope"], evidence["source"]
    order_id, attempt = source[0][2:4]
    _require(_require_capacity_participation_locked(db, expected_catalog))
    receipts = _receipt_history_locked(db, expected_catalog)
    reservations = _capacity_history_locked(db, expected_catalog)
    _require(len(receipts) == len(reservations) == 1
             and receipts[0][6] == _digest(evidence["trusted_admission_request"])
             and reservations[0][:6] == (
                 1, scope[3], scope[4], order_id, attempt, evidence["quantities"][0]))
    _require_admission_participation_locked(
        db, expected_catalog, ((1, evidence["trusted_admission_request"]),))
    _require(_require_settlement_reservation_coverage_locked(
        db, expected_catalog, scope=scope, revision=evidence["revision"],
        prior=evidence["prior"], source=source,
        trusted_source_digest=evidence["trusted_source_digest"],
        quantities=evidence["quantities"], prospective=(),
        trusted_capacity_digest=evidence["trusted_capacity_digest"]) == (0, 0))
    _require_reserved_capacity_locked(db, expected_catalog)
    _require_reserved_venue_source_locked(
        db, venue, expected_catalog, scope=scope, source=source,
        quantities=evidence["quantities"])
    receipt = _read_lifecycle_full_fill_locked(
        db, ledger, venue, order_id, terminal_event_id=source[1][1],
        expected_session=scope[3], expected_policy_revision=scope[4])
    _require(receipt == expected_receipt and receipt.qty == evidence["quantities"][0])
    order, snapshot, posted = _paired_buy_state(book, ledger, order_id, scope[3], receipt)
    _require(order.status == "ACKED" and order.filled == 0 and not posted
             and receipt.qty == order.qty)
    _verify_posted_ids(_SettlementCursor(db), ())
    return receipt, snapshot, reservations

def _post_pinned_incurred_first_buy(
        registry, *, expected_row, expected_catalog, expected,
        trusted_request_digest, checkpoint_pin, venue_config, evidence,
        fill, now):
    """Restricted CLEAR-only posting of one pre-existing full synthetic BUY.

    The independent owner must authenticate every pin, including the exact
    already-incurred predecessor and projected successor. This helper does
    not establish that authority, enroll a successor, synthesize execution,
    dispatch, or permit posting under LOSS. Never retry an uncertain write.
    The existing registry/commit fence remains unchanged.
    """
    op = _operation_identity(expected_row, expected, expected_catalog,
                             trusted_request_digest)
    _require(type(evidence) is dict and type(fill) is FillView
             and type(checkpoint_pin) is tuple and len(checkpoint_pin) == 2
             and type(checkpoint_pin[0]) is SessionEquityState
             and _aware(now) and now >= fill.occurred_at)
    evidence = evidence.copy()
    scope, state = evidence.get("scope"), checkpoint_pin[0]
    _require(type(scope) is tuple and len(scope) == 5
             and scope[:3] == (op["portfolio"], op["authority"], op["epoch"])
             and scope[3] == state.session_id and state.revision == 0
             and state.opening_equity == state.last_equity == INITIAL_EQUITY
             and not state.halted and venue_config.slippage_bps == 0
             and fill.fee == venue_config.fee_per_order
             and evidence.get("prior") == op["prior"]
             and evidence.get("revision") == 1)
    _require(expected_catalog == _reference_financial_catalog(
        session_id=scope[3], venue_config=venue_config,
        checkpoint_opening_receipt=state.opening_receipt,
        receipt_bearing=True, capacity_bearing=True))
    _require(_incurred_first_buy_request_digest(**evidence)
             == trusted_request_digest)
    source = evidence["source"]
    order_id = source[0][2]
    admission = ((1, evidence["trusted_admission_request"]),)
    enrollment = expected_row[:5] + expected_row[6:9]
    _prearm_pinned_operation(registry, expected_row=expected_row,
                             expected_catalog=expected_catalog, operation="settle")
    _stage_expected(registry, **op, expected=expected,
                    expected_enrollment=enrollment)
    fence = _StagedCommitFence(
        registry, **op, expected=expected, expected_catalog=expected_catalog,
        trusted_request_digest=trusted_request_digest,
        expected_enrollment=enrollment)
    with _open_enrolled_financial_connection(
            op["store"], device=expected_row[7], inode=expected_row[8]) as db:
        book = OfflineReservations.__new__(OfflineReservations)
        book._db, book._policy = db, DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db, ledger._session = db, scope[3]
        venue, cursor = _LocalVenueLifecycle(db), _SettlementCursor(db)
        checkpoint = SessionEquityCheckpoint(db)
        reads, tables = _cursor_settlement_scope(book, ledger, venue, cursor)
        reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
        tables["session_checkpoint"] = ()
        reads["operation_receipt"] = lambda: _receipt_history_locked(db, expected_catalog)
        tables["operation_receipt"] = ("financial_operation_receipts_v1",)
        reads["capacity_reservation"] = lambda: _capacity_history_locked(db, expected_catalog)
        tables["capacity_reservation"] = ()
        with _scoped_financial_write(
                db, reads, tables, commit_fence=fence,
                capacity_catalog=expected_catalog,
                capacity_admission_pins=(admission, admission)) as tx:
            # Full settled-cursor preflight cannot hold on an unposted receipt.
            # The incurred predecessor verifier below checks its exact empty
            # posting cursor and existing lifecycle instead.
            tx.check(_require_financial_snapshot_locked, db, expected_catalog,
                     session_id=scope[3], venue_config=venue_config)
            tx.check(_require_provisional_checkpoint_genesis, db,
                     session_id=scope[3], opening_receipt=state.opening_receipt)
            tx.require_at_commit(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            tx.check(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            receipt, initial, original_capacity = tx.check(
                _require_incurred_first_buy_predecessor_locked,
                db, book, ledger, venue, expected_catalog,
                trusted_request_digest=trusted_request_digest,
                expected_receipt=fill, **evidence)
            tx.check(_require, not initial.halted)
            original_venue = tx.check(venue.snapshot)
            tx.apply("operation_receipt", partial(
                _append_receipt_locked, db, expected_catalog,
                portfolio=op["portfolio"], authority=op["authority"], epoch=op["epoch"],
                revision=1, prior=op["prior"], operation="settle",
                request_digest=trusted_request_digest))
            result, snapshot = _apply_cursor_bound_full_fill_locked(
                tx, book, ledger, venue, cursor, order_id,
                terminal_event_id=source[1][1], expected_session=scope[3],
                expected_policy_revision=scope[4], expected_receipt=receipt, now=now)
            tx.require_at_commit(lambda: _require(
                venue.snapshot() == original_venue
                and _capacity_history_locked(db, expected_catalog) == original_capacity
                and ledger._order_row(order_id) == result
                and book._snapshot() == snapshot
                and result.status == "FILLED" and result.filled == receipt.qty
                and not snapshot.halted and not snapshot.pending
                and not snapshot.reserved_cash))
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=expected_catalog, expected=expected,
        request_digest=trusted_request_digest, expected_enrollment=enrollment)
    return result, snapshot, final
