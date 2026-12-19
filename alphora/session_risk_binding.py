"""Internal #42 comparison seam, not authorization or runtime rollover.

Book and marked account views must be captured by the same checked financial
owner, with independently authenticated fresh marks and effective policy.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import uuid
from decimal import (Context, Decimal, DecimalException, Inexact,
                     ROUND_CEILING, localcontext)
from .reservations import PaperBookSnapshot
from .risk import PaperAccount, RiskPolicy
from .session_equity import _amount, _receipt, _session
from .session_equity_history import revalidate_equity_epoch_in_transaction


def revalidate_session_risk_binding(
        db, expected, *, authority_id, account_digest, generation,
        book, account, effective_policy, expected_policy_receipt,
        expected_mark_receipt):
    """Compare exact current checkpoint, book and marked risk account.

    Does not acquire writer ownership, authenticate evidence, prove mark
    freshness, validate the reconciliation guard or authorize an order.
    The owner must poison/rollback a mismatched transaction and preserve
    durable quarantine. A matching halted state never permits a new BUY.
    """
    _receipt(expected_policy_receipt)
    _receipt(expected_mark_receipt)
    current = revalidate_equity_epoch_in_transaction(
        db, expected, authority_id=authority_id,
        account_digest=account_digest, generation=generation)
    state = current.state
    if (type(effective_policy) is not RiskPolicy
            or state.policy_receipt != expected_policy_receipt
            or state.policy.risk_policy() != effective_policy):
        raise ValueError("SESSION_RISK_POLICY_MISMATCH")
    if state.observations < 1 or state.last_mark_receipt != expected_mark_receipt:
        raise ValueError("SESSION_RISK_MARK_MISMATCH")
    if type(book) is not PaperBookSnapshot or type(account) is not PaperAccount:
        raise ValueError("SESSION_RISK_ACCOUNT_REQUIRED")
    if (book.session_id != state.session_id or account.session_id != state.session_id
            or _amount(book.session_open_equity, positive=True) != state.opening_equity
            or _amount(account.session_open_equity, positive=True) != state.opening_equity):
        raise ValueError("SESSION_RISK_OPENING_MISMATCH")
    if (type(book.halted) is not bool or type(account.halted) is not bool
            or book.halted != state.halted or account.halted != state.halted):
        raise ValueError("SESSION_RISK_HALT_MISMATCH")
    cash = _amount(book.cash)
    equity = _amount(account.equity, positive=True)
    if _amount(account.cash) != cash or cash > equity or equity != state.last_equity:
        raise ValueError("SESSION_RISK_ACCOUNT_MISMATCH")
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.traps[Inexact] = True
            if (type(account.day_pnl) is not Decimal or not account.day_pnl.is_finite()
                    or account.day_pnl != equity - state.opening_equity):
                raise ValueError("SESSION_RISK_PNL_MISMATCH")
    except DecimalException as exc:
        raise ValueError("SESSION_RISK_PNL_MISMATCH") from exc
    return current


def canonical_mark_vector_receipt(*, session_id, observed_at, source_receipt, marks):
    """Versioned content commitment, not a signature or freshness proof.

    The trusted owner must authenticate source_receipt and its observation
    time, persist this digest with the equity observation, and use the same
    complete mark vector for risk and reservation. No historical opaque
    receipt is silently accepted as a v1 vector commitment.
    """
    from .risk import _SYMBOL

    _session(session_id)
    _receipt(source_receipt)
    if type(observed_at) is not str or len(observed_at) != 20:
        raise ValueError("SESSION_RISK_MARK_TIME_REQUIRED")
    try:
        instant = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ")
        if instant.strftime("%Y-%m-%dT%H:%M:%SZ") != observed_at:
            raise ValueError("SESSION_RISK_MARK_TIME_REQUIRED")
    except ValueError as exc:
        raise ValueError("SESSION_RISK_MARK_TIME_REQUIRED") from exc
    if type(marks) is not dict or not marks:
        raise ValueError("SESSION_RISK_MARK_INPUT_REQUIRED")
    checked = []
    for symbol, value in marks.items():
        if type(symbol) is not str or not _SYMBOL.fullmatch(symbol):
            raise ValueError("SESSION_RISK_MARK_INPUT_REQUIRED")
        checked.append((symbol, format(_amount(value, positive=True), ".2f")))
    wire = json.dumps(["alphora-mark-vector-v1", session_id, observed_at,
                       source_receipt, sorted(checked)],
                      ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


def _require_fresh_mark_vector(*, session_id, observed_at, evaluated_at):
    """Compare against an owner-supplied clock, never authenticate that clock."""
    from .offline_portfolio_mark import MAX_MARK_AGE_SECONDS, _session_id_ok

    try:
        if (type(evaluated_at) is not datetime or evaluated_at.tzinfo is None
                or evaluated_at.utcoffset() is None):
            raise ValueError("missing aware evaluation time")
        checked = evaluated_at.astimezone(timezone.utc)
        observed = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
        if observed.strftime("%Y-%m-%dT%H:%M:%SZ") != observed_at:
            raise ValueError("noncanonical observation time")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("SESSION_RISK_MARK_TIME_REQUIRED") from exc
    if not (_session_id_ok(session_id, observed)
            and _session_id_ok(session_id, checked)):
        raise ValueError("SESSION_RISK_MARK_SESSION_MISMATCH")
    if not timedelta(0) <= checked - observed <= timedelta(seconds=MAX_MARK_AGE_SECONDS):
        raise ValueError("SESSION_RISK_MARK_NOT_FRESH")


def revalidate_marked_buy_inputs(db, expected, *, book, account, marks,
                                 proposal, observed_at, evaluated_at, source_receipt,
                                 **binding):
    """Reconstruct held/pending exposure from a checked book and mark set.

    Internal comparison only. The owner must authenticate the mark set and
    receipt together, supply a trusted current evaluation time, establish guard
    state, and check fee funding, available cash, and actual admission under
    serialized ownership. The owner must recheck freshness at admission, not
    reuse this comparison as a historical authorization.
    Never treat this return value as order permission.
    """
    from .risk import BuyProposal, _SYMBOL
    from .runner import _marked_instrument_exposure

    current = revalidate_session_risk_binding(
        db, expected, book=book, account=account, **binding)
    if (type(proposal) is not BuyProposal or type(proposal.symbol) is not str
            or not _SYMBOL.fullmatch(proposal.symbol) or type(marks) is not dict):
        raise ValueError("SESSION_RISK_MARK_INPUT_REQUIRED")
    # Use one private snapshot for both the content commitment and all
    # subsequent calculations. A mutable caller dictionary must not permit
    # a different vector to be used after its digest has been checked.
    # The owner still must bind this observation to its immutable admission
    # intent; this is not protection against a later venue-side substitution.
    mark_snapshot = marks.copy()
    if canonical_mark_vector_receipt(
            session_id=current.state.session_id, observed_at=observed_at,
            source_receipt=source_receipt, marks=mark_snapshot) != current.state.last_mark_receipt:
        raise ValueError("SESSION_RISK_MARK_VECTOR_MISMATCH")
    _require_fresh_mark_vector(session_id=current.state.session_id,
                               observed_at=observed_at, evaluated_at=evaluated_at)
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            ctx.traps[Inexact] = True
            required = {proposal.symbol}
            held_symbols = set()
            pending_ids = set()
            reserved = Decimal(0)
            equity = _amount(book.cash)
            for symbol, qty, basis in book.positions:
                if (type(symbol) is not str or not _SYMBOL.fullmatch(symbol)
                        or symbol in held_symbols or type(qty) is not int or qty <= 0):
                    raise ValueError("SESSION_RISK_BOOK_EXPOSURE_MISMATCH")
                held_symbols.add(symbol)
                required.add(symbol)
                _amount(basis)
            for ident, symbol, qty, value in book.pending:
                if (type(ident) is not str or not ident or ident in pending_ids
                        or type(symbol) is not str or not _SYMBOL.fullmatch(symbol)
                        or type(qty) is not int or qty <= 0):
                    raise ValueError("SESSION_RISK_BOOK_EXPOSURE_MISMATCH")
                pending_ids.add(ident)
                required.add(symbol)
                reserved += _amount(value, positive=True)
            if not required.issubset(mark_snapshot):
                raise ValueError("SESSION_RISK_MARK_INPUT_REQUIRED")
            checked = {symbol: _amount(mark_snapshot[symbol], positive=True)
                       for symbol in required}
            for symbol, qty, _basis in book.positions:
                equity += Decimal(qty) * checked[symbol]
            if (equity != account.equity or reserved != _amount(book.reserved_cash)
                    or _amount(book.available_cash) != book.cash - reserved):
                raise ValueError("SESSION_RISK_BOOK_EXPOSURE_MISMATCH")
            held, pending = _marked_instrument_exposure(
                book, proposal.symbol, checked[proposal.symbol])
            for value in (proposal.existing_instrument_value,
                          proposal.pending_included_value):
                if type(value) is not Decimal or not value.is_finite():
                    raise ValueError("SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH")
            if (proposal.existing_instrument_value != held + pending
                    or proposal.pending_included_value != pending):
                raise ValueError("SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH")
    except (DecimalException, TypeError, OverflowError) as exc:
        raise ValueError("SESSION_RISK_BOOK_EXPOSURE_MISMATCH") from exc
    return current


def require_admission_mark_window(*, calendar, expected_calendar_sha256,
                                  expected_venue_mic, session_id,
                                  observed_at, evaluated_at):
    """Inert comparison; the owner must authenticate calendar pin and clock.

    Reject sessions containing venue halts in the first integration slice,
    and reject at the close (half-open interval). Not an admission permit.
    """
    from .research.session_calendar import CalendarReceipt, inspect_session_calendar

    _require_fresh_mark_vector(session_id=session_id, observed_at=observed_at,
                               evaluated_at=evaluated_at)
    _receipt(expected_calendar_sha256)
    if (type(calendar) is not CalendarReceipt
            or calendar.sha256 != expected_calendar_sha256
            or calendar.venue_mic != expected_venue_mic):
        raise ValueError("SESSION_RISK_CALENDAR_PIN_MISMATCH")
    try:
        verified = inspect_session_calendar(
            calendar.days, venue_mic=calendar.venue_mic,
            start=calendar.start, end=calendar.end, source=calendar.source,
            revision=calendar.revision, license_claim=calendar.license_claim,
            as_of=calendar.as_of, expected_sha256=expected_calendar_sha256)
        observed = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
        evaluated = evaluated_at.astimezone(timezone.utc)
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("SESSION_RISK_CALENDAR_INVALID") from exc
    if verified.as_of.astimezone(timezone.utc) > observed:
        raise ValueError("SESSION_RISK_CALENDAR_LOOKAHEAD")
    day = next((d for d in verified.days if d.day.isoformat() == session_id), None)
    if day is None or day.kind == "CLOSED" or day.venue_halts:
        raise ValueError("SESSION_RISK_CALENDAR_UNSUPPORTED_SESSION")
    if not (day.opens_at.astimezone(timezone.utc) <= observed <= evaluated
            < day.closes_at.astimezone(timezone.utc)):
        raise ValueError("SESSION_RISK_MARK_OUTSIDE_SESSION")


def derive_paper_round_trip_costs(*, stop_price, fee_per_order, slippage_bps):
    """Derive comparison budgets from the owner's pinned simulator settings.

    One full entry and one full exit, with the existing per-order fee and
    proportional adverse SELL price adjustment at the proposed stop mark.
    Round the adverse amount UP to cents, conservatively bounding the
    simulator's nearest-cent price rounding at that mark. This does not
    cover gaps through the stop, replacement/partial orders or later
    execution. The owner must authenticate the replay enrollment, derive
    these settings under its transaction and bind the result to the intent.
    The result is neither a policy receipt nor permission to dispatch.
    """
    try:
        stop = _amount(stop_price, positive=True)
        fee = _amount(fee_per_order)
        # Match the bounded replay's decimal wire domain (up to eight
        # fractional digits), not arbitrary user-supplied Decimal exponents.
        if (type(slippage_bps) is not Decimal or not slippage_bps.is_finite()
                or not Decimal(0) <= slippage_bps < Decimal(10000)):
            raise ValueError("invalid slippage")
        parts = slippage_bps.as_tuple()
        if len(parts.digits) > 12 or not -8 <= parts.exponent <= 4:
            raise ValueError("invalid slippage")
        with localcontext(Context(prec=100)) as ctx:
            ctx.traps[Inexact] = True
            adverse = stop * slippage_bps / Decimal(10000)
            # This is the sole intentional inexact operation. All prior
            # arithmetic must remain exact irrespective of caller context.
            ctx.traps[Inexact] = False
            adverse = adverse.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        return dict(fee_budget=fee, exit_fee_budget=fee,
                    exit_slippage_per_share=adverse)
    except (DecimalException, ValueError, TypeError, OverflowError) as exc:
        raise ValueError("SESSION_RISK_EXECUTION_COST_POLICY_INVALID") from exc


def _clock_schema_snapshot(db):
    """Diagnostic for main/TEMP DDL invisible to total_changes.

    Includes the connection's database topology, schema versions and catalog
    contents. This is not a trusted schema pin or a sandbox for callbacks.
    The financial owner must prohibit connection-capable callbacks in runtime.
    """
    # Inspect topology first: even a read of temp.sqlite_schema initializes
    # TEMP on a clean connection, incompatible with a main-only owner.
    topology = tuple(tuple(row) for row in db.execute("PRAGMA database_list"))
    schemas = ("main", "temp") if any(row[1] == "temp" for row in topology) else ("main",)
    catalogs = []
    for schema in schemas:
        version = db.execute(f"PRAGMA {schema}.schema_version").fetchone()[0]
        rows = tuple(tuple(row) for row in db.execute(
            f"SELECT type, name, tbl_name, rootpage, sql "
            f"FROM {schema}.sqlite_schema ORDER BY type, name"))
        catalogs.append((schema, version, rows))
    return topology, tuple(catalogs)


def _sample_admission_clock(db, read_clock):
    """Detect accidental transaction replacement during a clock callback.

    A nested savepoint disappears on COMMIT or ROLLBACK, even if the
    callback starts another transaction. This is a continuity diagnostic,
    not a security boundary against code with arbitrary connection access.
    Never rollback a caller's genuine safety observation here.
    """
    if not db.in_transaction:
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_REQUIRED")
    marker = "risk_clock_" + uuid.uuid4().hex
    try:
        schema_before = _clock_schema_snapshot(db)
        db.execute(f"SAVEPOINT {marker}")
    except sqlite3.Error as exc:
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_CHANGED") from exc
    try:
        return read_clock()
    finally:
        if not db.in_transaction:
            raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_REQUIRED")
        try:
            db.execute(f"RELEASE SAVEPOINT {marker}")
            if _clock_schema_snapshot(db) != schema_before:
                raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_CHANGED")
        except sqlite3.Error as exc:
            raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_CHANGED") from exc


def revalidate_admission_marked_buy_inputs(
        db, expected, *, calendar, expected_calendar_sha256, expected_venue_mic,
        read_clock, observed_at, fee_budget, exit_fee_budget,
        exit_slippage_per_share, **inputs):
    """Compare inside the caller's existing write transaction, not a permit.

    Sample after owner lock acquisition, then again after risk comparison.
    Neither a callable nor in_transaction establishes clock authentication
    or writer ownership. Owner must recheck before final venue mutation.
    The entry fee budget must be bound to the immutable reservation intent.
    Exit fee and adverse per-share exit slippage are explicit planned-loss
    inputs, in cents; the owner must derive them from its pinned execution
    cost policy, not an untrusted request. They are not a stop-fill guarantee.
    Entry funding and exposure include entry fees only; actual exit funding
    and settlement need their own owner-managed checks. No authorization.
    """
    if not db.in_transaction or not callable(read_clock):
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_REQUIRED")

    def check_window(now):
        require_admission_mark_window(
            calendar=calendar, expected_calendar_sha256=expected_calendar_sha256,
            expected_venue_mic=expected_venue_mic,
            session_id=expected.state.session_id, observed_at=observed_at,
            evaluated_at=now)

    starting_changes = db.total_changes
    first = _sample_admission_clock(db, read_clock)
    check_window(first)
    # A prospective pending BUY must use the same conservative valuation
    # as existing pending BUYs: at least the current mark or limit notional,
    # whichever is higher. The pure risk gate alone uses limit notional.
    # Keep a private vector for both checks. Conservatively add the new fee
    # budget even when the mark dominates the limit; existing pending fees
    # are already included in reconstructed exposure. Owner must bind fees.
    if type(inputs.get("marks")) is not dict:
        raise ValueError("SESSION_RISK_MARK_INPUT_REQUIRED")
    inputs["marks"] = inputs["marks"].copy()
    current = revalidate_marked_buy_inputs(
        db, expected, observed_at=observed_at, evaluated_at=first, **inputs)
    # Matching halted views are valid for reconciliation, but never for
    # prospective BUY admission, including after equity has rebounded.
    if current.state.halted:
        raise ValueError("SESSION_RISK_DAILY_LOSS_HALT")
    proposal = inputs["proposal"]
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            ctx.traps[Inexact] = True
            quantity = proposal.quantity
            if (type(quantity) is not Decimal or not quantity.is_finite()
                    or quantity <= 0 or quantity != quantity.to_integral_value()):
                raise ValueError("SESSION_RISK_PROSPECTIVE_EXPOSURE_INVALID")
            price = _amount(proposal.price, positive=True)
            mark = _amount(inputs["marks"][proposal.symbol], positive=True)
            try:
                fees = _amount(fee_budget)
            except ValueError as exc:
                raise ValueError("SESSION_RISK_PROSPECTIVE_FEE_INVALID") from exc
            projected = (proposal.existing_instrument_value
                         + quantity * max(price, mark) + fees)
            policy = current.state.policy.risk_policy()
            ceiling = current.state.last_equity * policy.max_instrument_fraction
            if projected > ceiling:
                raise ValueError("SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED")
            # The reservation is funded at its limit plus fees; risk is
            # planned stop loss plus the same fee budget. Pending cash is
            # unavailable even if it remains part of total book cash.
            try:
                stop = _amount(proposal.stop_price, positive=True)
            except ValueError as exc:
                raise ValueError("SESSION_RISK_PROSPECTIVE_STOP_INVALID") from exc
            if stop >= price:
                raise ValueError("SESSION_RISK_PROSPECTIVE_STOP_INVALID")
            try:
                exit_fees = _amount(exit_fee_budget)
                adverse_exit = _amount(exit_slippage_per_share)
            except ValueError as exc:
                raise ValueError("SESSION_RISK_PROSPECTIVE_EXIT_COST_INVALID") from exc
            if adverse_exit > stop:
                raise ValueError("SESSION_RISK_PROSPECTIVE_EXIT_COST_INVALID")
            planned_loss = quantity * (price - stop + adverse_exit) + fees + exit_fees
            if planned_loss > current.state.last_equity * policy.risk_per_trade_fraction:
                raise ValueError("SESSION_RISK_PROSPECTIVE_TRADE_RISK_EXCEEDED")
            if quantity * price + fees > _amount(inputs["book"].available_cash):
                raise ValueError("SESSION_RISK_PROSPECTIVE_CASH_EXCEEDED")
    except (DecimalException, TypeError, OverflowError) as exc:
        raise ValueError("SESSION_RISK_PROSPECTIVE_EXPOSURE_INVALID") from exc
    final = _sample_admission_clock(db, read_clock)
    check_window(final)
    if final.astimezone(timezone.utc) < first.astimezone(timezone.utc):
        raise ValueError("SESSION_RISK_CLOCK_REGRESSION")
    # A clock provider may reenter the same connection despite writer exclusion.
    # Reject a superseded checkpoint or lost transaction after the last sample.
    # This is not proof of continuous ownership or actual mutation fencing.
    if not db.in_transaction:
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_REQUIRED")
    checked = revalidate_equity_epoch_in_transaction(
        db, current, authority_id=inputs["authority_id"],
        account_digest=inputs["account_digest"], generation=inputs["generation"])
    # Checkpoint equality does not cover sibling tables. Reject even
    # rolled-back same-connection DML conservatively; the caller owns
    # rollback/quarantine. This counter is not a complete write-set proof.
    if db.total_changes != starting_changes:
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_CHANGED")
    return checked


def _paper_buy_cost_intent(*, expected, order_id, enrollment_digest,
                           proposal, fee_per_order, slippage_bps):
    """Canonical owner comparison evidence for one LIMIT/DAY BUY.

    The enrollment digest and cost settings MUST originate in the checked
    owner's actual locked replay enrollment. This function neither parses
    nor authenticates that enrollment. Bind the exact current history as
    well as the opening epoch: this is a fresh admission witness, not an
    idempotency key for an already committed historical order.
    """
    from .risk import BuyProposal, _SYMBOL
    from .session_equity_history import EquityEpochSnapshot

    if (type(expected) is not EquityEpochSnapshot
            or type(proposal) is not BuyProposal
            or type(proposal.symbol) is not str
            or not _SYMBOL.fullmatch(proposal.symbol)):
        raise ValueError("SESSION_RISK_COST_INTENT_INVALID")
    for value in (order_id, enrollment_digest, expected.epoch_digest,
                  expected.history_digest, expected.state.policy_receipt):
        _receipt(value)
    quantity = proposal.quantity
    if (type(quantity) is not Decimal or not quantity.is_finite()
            or not 0 < quantity <= 2**63 - 1
            or quantity != quantity.to_integral_value()):
        raise ValueError("SESSION_RISK_COST_INTENT_INVALID")
    price = _amount(proposal.price, positive=True)
    stop = _amount(proposal.stop_price, positive=True)
    if stop >= price:
        raise ValueError("SESSION_RISK_COST_INTENT_INVALID")
    costs = derive_paper_round_trip_costs(
        stop_price=stop, fee_per_order=fee_per_order,
        slippage_bps=slippage_bps)
    # The helper above validates and bounds the decimal domain before
    # serialization. Equivalent decimal spellings have identical identity.
    bps = format(slippage_bps, "f")
    if "." in bps:
        bps = bps.rstrip("0").rstrip(".")
    if slippage_bps == 0:
        bps = "0"
    wire = json.dumps([
        "alphora-paper-buy-cost-intent-v1", "paper", "BUY", "LIMIT", "DAY",
        order_id, enrollment_digest, expected.state.session_id,
        expected.epoch_digest, expected.history_digest,
        expected.state.policy_receipt, proposal.symbol, int(quantity),
        format(price, ".2f"), format(stop, ".2f"), bps,
        [format(costs[name].copy_abs(), ".2f") for name in
         ("fee_budget", "exit_fee_budget", "exit_slippage_per_share")],
    ], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode("ascii")).hexdigest(), costs


def canonical_paper_buy_cost_intent_receipt(**inputs):
    """Owner-side content commitment, NOT authenticated evidence or a permit."""
    receipt, _ = _paper_buy_cost_intent(**inputs)
    return receipt


def revalidate_enrolled_admission_marked_buy_inputs(
        db, expected, *, order_id, enrollment_digest, fee_per_order,
        slippage_bps, expected_cost_intent_receipt, **inputs):
    """Derive costs once and compare an independently pinned intent.

    The owner must pin the receipt independently of the request, verify its
    actual enrollment and hold mandatory financial-writer ownership. Never
    accept both a receipt and its preimage from an untrusted caller. Use the
    same frozen order terms for subsequent reservation and venue mutations.
    This internal seam is not operational admission or historical ACK replay.
    """
    if not db.in_transaction:
        raise ValueError("SESSION_RISK_ADMISSION_CONTEXT_REQUIRED")
    _receipt(expected_cost_intent_receipt)
    if any(name in inputs for name in
           ("fee_budget", "exit_fee_budget", "exit_slippage_per_share")):
        raise ValueError("SESSION_RISK_RAW_COST_OVERRIDE")
    actual, costs = _paper_buy_cost_intent(
        expected=expected, order_id=order_id, enrollment_digest=enrollment_digest,
        proposal=inputs.get("proposal"), fee_per_order=fee_per_order,
        slippage_bps=slippage_bps)
    if actual != expected_cost_intent_receipt:
        raise ValueError("SESSION_RISK_COST_INTENT_MISMATCH")
    return revalidate_admission_marked_buy_inputs(db, expected, **inputs, **costs)


def revalidate_locked_book_enrolled_buy_inputs(
        db, expected, *, reservation_book, **inputs):
    """Owner-only comparison using the actual book on the same connection.

    A detached snapshot can be stale even if cash, mark and equity history
    have not changed (a competing reservation does not spend cash). Never
    accept a caller-provided book view here. This is not an authorization,
    does not acquire a write lock, and must run under the mandatory financial
    owner with authenticated marks/cost enrollment. The owner must handle
    rollback/quarantine on error and reserve atomically before releasing it.
    """
    from .reservations import OfflineReservations

    if (type(reservation_book) is not OfflineReservations
            or reservation_book._db is not db or not db.in_transaction
            or any(row[1] != "main" for row in db.execute("PRAGMA database_list"))):
        raise ValueError("SESSION_RISK_LOCKED_BOOK_REQUIRED")
    if "book" in inputs:
        raise ValueError("SESSION_RISK_DETACHED_BOOK_OVERRIDE")
    if reservation_book._guard_state() != ("CLEAR", None):
        raise ValueError("SESSION_RISK_BOOK_GUARDED")
    before = reservation_book._snapshot()
    checked = revalidate_enrolled_admission_marked_buy_inputs(
        db, expected, book=before, **inputs)
    if (reservation_book._db is not db or not db.in_transaction
            or reservation_book._guard_state() != ("CLEAR", None)
            or reservation_book._snapshot() != before
            or any(row[1] != "main" for row in db.execute("PRAGMA database_list"))):
        raise ValueError("SESSION_RISK_LOCKED_BOOK_CHANGED")
    return checked
