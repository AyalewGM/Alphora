"""Experimental append-only recovery capacity on the common financial writer.

Fresh synthetic receipt-bearing stores only; never install on an existing
store. An independently authenticated admission request must bind the
reservation. No runtime enrollment, release/compaction, admission, settlement
or permission to dispatch. Retain all reserved headroom even after an effect
is posted; conservative double counting is intentional until a reviewed
consumption protocol is available. All callers must use the scoped owner and
provide the independently pinned capacity catalog. The scoped writer enforces
entry and final capacity checks even on writes without new admissions.
"""
from ._financial_operation_receipt import (
    _receipt_history_locked, _require_successor_receipt_capacity_locked,
)
from ._financial_operation_registry import _digest, _advanceable_revision
from ._independent_veto_prepare import _identity
from ._settlement_request_evidence import _hash, _MAX_EFFECTS
from ._settlement_effect_projection import _MAX_SOURCE

_ERROR = "FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED"
_CAPACITY_DDL = """CREATE TABLE financial_capacity_reservations_v1 (
    successor INTEGER PRIMARY KEY CHECK (successor>0),
    session TEXT NOT NULL,
    policy TEXT NOT NULL,
    order_id TEXT NOT NULL UNIQUE,
    attempt TEXT NOT NULL UNIQUE,
    shares INTEGER NOT NULL CHECK (shares>0),
    other_receipts INTEGER NOT NULL CHECK (other_receipts>0),
    other_rows INTEGER NOT NULL CHECK (other_rows>=0),
    other_bytes INTEGER NOT NULL CHECK (other_bytes>=0),
    max_cell INTEGER NOT NULL CHECK (max_cell>=0),
    admission_digest TEXT NOT NULL
)"""


def _capacity_row(*, revision, session, policy, order, attempt, shares,
                  other_receipts, other_rows, other_bytes, max_cell,
                  admission_digest):
    from ._financial_preflight import (
        _COMMITMENT_MAX_ROWS, _COMMITMENT_MAX_ENCODED_BYTES,
        _COMMITMENT_MAX_CELL_UNITS,
    )
    if (type(shares) is not int or not 0 < shares <= _MAX_EFFECTS
            or type(other_receipts) is not int
            or not 0 < other_receipts <= _COMMITMENT_MAX_ROWS
            or type(other_rows) is not int
            or not 0 <= other_rows <= _COMMITMENT_MAX_ROWS
            or type(other_bytes) is not int
            or not 0 <= other_bytes <= _COMMITMENT_MAX_ENCODED_BYTES
            or type(max_cell) is not int
            or not 0 <= max_cell <= _COMMITMENT_MAX_CELL_UNITS):
        raise ValueError(_ERROR)
    return (_advanceable_revision(revision) + 1, *map(
        _identity, (session, policy, order, attempt)), shares,
        other_receipts, other_rows, other_bytes, max_cell,
        _digest(admission_digest))


def _capacity_request_digest(*, portfolio, authority, epoch, prior,
                             operation, **reservation):
    """Bind independently derived budgets to the admission request and receipt."""
    scope = tuple(map(_identity, (portfolio, authority, epoch)))
    if scope[0] == scope[1]:
        raise ValueError(_ERROR)
    row = _capacity_row(**reservation)
    return _hash(b"alphora-capacity-reservation-request-v1\0",
                 (scope, _digest(prior), _identity(operation), row))


def _bound_digest(receipt, row):
    return _capacity_request_digest(
        portfolio=receipt[1], authority=receipt[2], epoch=receipt[3],
        prior=receipt[5], operation=receipt[4], revision=row[0] - 1,
        session=row[1], policy=row[2], order=row[3], attempt=row[4],
        shares=row[5], other_receipts=row[6], other_rows=row[7],
        other_bytes=row[8], max_cell=row[9], admission_digest=row[10])


def _capacity_history_locked(db, expected_catalog):
    """Verify the exact schema and every reservation against its receipt."""
    if (expected_catalog is None or ("table", "financial_capacity_reservations_v1",
            "financial_capacity_reservations_v1", _CAPACITY_DDL)
            not in expected_catalog[2]):
        raise ValueError(_ERROR)
    receipts = _receipt_history_locked(db, expected_catalog)
    rows = tuple(db.execute(
        "SELECT successor,session,policy,order_id,attempt,shares,other_receipts,"
        "other_rows,other_bytes,max_cell,admission_digest FROM "
        "main.financial_capacity_reservations_v1 ORDER BY successor LIMIT ?",
        (_MAX_EFFECTS + 1,)))
    if len(rows) > _MAX_EFFECTS:
        raise ValueError(_ERROR)
    previous = 0
    orders, attempts = set(), set()
    for row in rows:
        successor = row[0]
        if (type(successor) is not int or not previous < successor <= len(receipts)
                or row[1:3] != rows[0][1:3]
                or row[3] in orders or row[4] in attempts
                or _bound_digest(receipts[successor - 1], row)
                != receipts[successor - 1][6]):
            raise ValueError(_ERROR)
        previous = successor
        orders.add(row[3])
        attempts.add(row[4])
    return rows


def _require_envelope_locked(db, expected_catalog, rows, *, new_row=None):
    """Charge reserved future effects, acceptance events and all receipt growth.

    No deletion or posted-effect credit. Other row/byte budgets are conservative
    independently derived bounds for every additional write, including safety
    and reconciliation, table count framing and future replacements. The
    owner must authenticate those bounds and prove complete enrollment.
    """
    from ._financial_preflight import (
        _commitment_row, _financial_state_evidence_locked,
    )
    reserved = rows if new_row is None else rows + (new_row,)
    if not reserved:
        return _financial_state_evidence_locked(db, expected_catalog)
    shares = sum(row[5] for row in reserved)
    if shares > _MAX_EFFECTS or shares + len(reserved) > _MAX_SOURCE:
        raise ValueError("SETTLEMENT_RECOVERY_CAPACITY_EXCEEDED")
    extra_rows = sum(row[7] for row in reserved)
    extra_bytes = sum(row[8] for row in reserved)
    if new_row is not None:
        extra_rows += 1
        extra_bytes += (8 + len(_commitment_row(new_row))
                        + len(str(len(reserved))) - len(str(len(rows))))
    return _require_successor_receipt_capacity_locked(
        db, expected_catalog,
        outstanding_receipts=shares + sum(row[6] for row in reserved),
        other_additional_rows=extra_rows,
        other_additional_encoded_bytes=extra_bytes,
        other_max_cell_units=max(row[9] for row in reserved))


def _require_capacity_participation_locked(db, expected_catalog):
    """Detect the experimental namespace inside the owner's transaction.

    A detected namespace cannot be used without the exact independently
    supplied catalog; do not derive the expected catalog from the target.
    This check is not external authentication or proof of complete enrollment.
    """
    from ._financial_preflight import _catalog
    if not db.in_transaction:
        raise ValueError(_ERROR)
    present = db.execute(
        "SELECT 1 FROM main.sqlite_master "
        "WHERE lower(name)='financial_capacity_reservations_v1' LIMIT 1"
    ).fetchone() is not None
    if not present:
        if expected_catalog is not None:
            raise ValueError(_ERROR)
        return False
    if expected_catalog is None or _catalog(db) != expected_catalog:
        raise ValueError(_ERROR)
    return True


def _require_admission_participation_locked(db, expected_catalog, admissions):
    """Compare reservation enrollment with an independently classified receipt set.

    The protected owner must authenticate the complete immutable classification,
    including legitimate non-admission receipts. An opaque request digest or
    caller-selected operation name cannot establish operation kind. This helper
    verifies equality, not authenticity of the supplied pin.
    """
    if type(admissions) is not tuple or len(admissions) > _MAX_EFFECTS:
        raise ValueError(_ERROR)
    previous = 0
    for pin in admissions:
        if (type(pin) is not tuple or len(pin) != 2
                or type(pin[0]) is not int or pin[0] <= previous):
            raise ValueError(_ERROR)
        _digest(pin[1])
        previous = pin[0]
    receipts = _receipt_history_locked(db, expected_catalog)
    rows = _capacity_history_locked(db, expected_catalog)
    actual = tuple((row[0], receipts[row[0]-1][6]) for row in rows)
    if actual != admissions:
        raise ValueError(_ERROR)


def _require_reserved_capacity_locked(db, expected_catalog):
    """Final read-only invariant for every write in this experimental mode."""
    return _require_envelope_locked(
        db, expected_catalog, _capacity_history_locked(db, expected_catalog))


def _append_capacity_reservation_locked(db, expected_catalog, *,
                                        trusted_request_digest, **reservation):
    """Reserve one admitted order under the same transaction as its receipt.

    Append the provisional admission receipt first, then this reservation via
    a separate registered write-set component. A caught failure poisons the
    scoped owner. No commit or authorization here. Duplicate order, attempt
    or receipt rejects; replay requires reconciliation, not another append.
    """
    row = _capacity_row(**reservation)
    old = _capacity_history_locked(db, expected_catalog)
    receipts = _receipt_history_locked(db, expected_catalog)
    if (not receipts or row[0] != len(receipts)
            or (old and (row[0] <= old[-1][0] or row[1:3] != old[0][1:3]))
            or any(row[3] == item[3] or row[4] == item[4] for item in old)
            or _bound_digest(receipts[-1], row) != _digest(trusted_request_digest)
            or receipts[-1][6] != trusted_request_digest):
        raise ValueError(_ERROR)
    _require_envelope_locked(db, expected_catalog, old, new_row=row)
    before = db.total_changes
    cursor = db.execute(
        "INSERT INTO main.financial_capacity_reservations_v1 VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?)", row)
    if (cursor.rowcount != 1 or db.total_changes - before != 1
            or _capacity_history_locked(db, expected_catalog) != old + (row,)):
        raise ValueError(_ERROR)
    _require_reserved_capacity_locked(db, expected_catalog)
    return row


def _require_settlement_reservation_coverage_locked(
        db, expected_catalog, *, scope, revision, prior, source,
        trusted_source_digest, quantities, prospective, trusted_capacity_digest):
    """Require complete reservation coverage before considering settlement.

    Every accepted order (including terminal orders) and every still
    prospective or ambiguous attempt must correspond to exactly one durable
    reservation with its original quantity and scope. No proposed new
    admissions are permitted in this settlement-only check. A terminal event
    is not evidence of posting. Never reduce headroom or grant dispatch here.

    The protected owner must independently authenticate the complete source,
    quantity witness, operation type and predecessor; this read-only check
    binds those supplied pins to the current experimental financial store.
    Cross-session source/reservation history is deliberately unsupported.
    """
    from ._financial_preflight import _financial_state_evidence_locked
    from ._settlement_effect_projection import _verify_quantity_capacity

    if not db.in_transaction:
        raise ValueError(_ERROR)
    envelope = _verify_quantity_capacity(
        trusted_capacity_digest=trusted_capacity_digest, scope=scope,
        revision=revision, prior=prior, source=source,
        trusted_source_digest=trusted_source_digest, quantities=quantities,
        prospective=prospective)
    receipts = _receipt_history_locked(db, expected_catalog)
    rows = _capacity_history_locked(db, expected_catalog)
    if (len(receipts) != revision
            or _financial_state_evidence_locked(db, expected_catalog)[0] != prior
            or any(receipt[1:4] != scope[:3] for receipt in receipts)
            or any(row[1:3] != scope[3:] for row in rows)):
        raise ValueError(_ERROR)
    witnessed = tuple((event[2], event[3], qty)
                      for event, qty in zip(source, quantities)
                      if event[4] == "ACCEPTED") + prospective
    reserved = tuple((row[3], row[4], row[5]) for row in rows)
    if (len(witnessed) != len(reserved)
            or sorted(witnessed) != sorted(reserved)):
        raise ValueError(_ERROR)
    return envelope


def _reserved_settlement_successor_digest(
        *, scope, revision, prior, admission_pins, predecessor, successor):
    """Bind a proposed multi-order extension without authorizing financial DML.

    Each witness is (source, quantities, prospective, source_digest,
    capacity_digest). Both witnesses and the complete admission classification
    must be independently authenticated by the common owner. The successor
    may consume already reserved obligations only; it may not rewrite the
    witnessed prefix. This is a same-session prerequisite, not a migration,
    persisted-source authentication, or operational settlement entry point.
    """
    from ._settlement_effect_projection import _verify_quantity_capacity

    if (type(admission_pins) is not tuple
            or len(admission_pins) > _MAX_EFFECTS):
        raise ValueError(_ERROR)
    last = 0
    for pin in admission_pins:
        if (type(pin) is not tuple or len(pin) != 2
                or type(pin[0]) is not int or not last < pin[0] <= revision):
            raise ValueError(_ERROR)
        _digest(pin[1])
        last = pin[0]
    for witness in (predecessor, successor):
        if type(witness) is not tuple or len(witness) != 5:
            raise ValueError(_ERROR)
        source, quantities, prospective, source_pin, capacity_pin = witness
        _verify_quantity_capacity(
            scope=scope, revision=revision, prior=prior, source=source,
            trusted_source_digest=source_pin, quantities=quantities,
            prospective=prospective, trusted_capacity_digest=capacity_pin)

    before, before_qty = predecessor[:2]
    after, after_qty = successor[:2]
    if (len(after) <= len(before) or after[:len(before)] != before
            or after_qty[:len(before_qty)] != before_qty
            or not any(row[4] != "ACCEPTED" for row in after[len(before):])):
        raise ValueError(_ERROR)
    return _hash(b"alphora-reserved-settlement-successor-v1\x00", (
        scope, revision, prior, admission_pins, predecessor, successor))


def _require_reserved_settlement_successor_locked(
        db, expected_catalog, *, trusted_request_digest, scope, revision,
        prior, admission_pins, predecessor, successor):
    """Check both independently pinned histories against one durable predecessor.

    Call before any successor receipt or DML under the common owner. This
    gate neither installs a successor nor releases reserved headroom. Actual
    source authenticity, economic effects, exact successor commitments and
    registry fencing are separate mandatory checks; existing runtime
    first-order and single-session restrictions are unchanged.
    """
    if not db.in_transaction:
        raise ValueError(_ERROR)
    if (_reserved_settlement_successor_digest(
            scope=scope, revision=revision, prior=prior,
            admission_pins=admission_pins, predecessor=predecessor,
            successor=successor) != _digest(trusted_request_digest)):
        raise ValueError(_ERROR)
    if not _require_capacity_participation_locked(db, expected_catalog):
        raise ValueError(_ERROR)
    _require_admission_participation_locked(db, expected_catalog, admission_pins)
    envelopes = []
    for witness in (predecessor, successor):
        source, quantities, prospective, source_pin, capacity_pin = witness
        envelopes.append(_require_settlement_reservation_coverage_locked(
            db, expected_catalog, scope=scope, revision=revision, prior=prior,
            source=source, trusted_source_digest=source_pin, quantities=quantities,
            prospective=prospective, trusted_capacity_digest=capacity_pin))
    _require_reserved_capacity_locked(db, expected_catalog)
    return tuple(envelopes), _capacity_history_locked(db, expected_catalog)


def _require_created_buy_capacity_locked(db, expected_catalog, *, session, policy):
    """Bind the experimental V3 admission catalog to actual order and hold rows.

    All durable reservations must cover exactly the existing unsent BUY
    obligations, with original quantities and session/policy scope. Check at
    entry and before COMMIT, independent of the caller's receipt classification.
    No accepted attempts, SELLs, partial fills, settlement or capacity release
    are supported by this restricted admission-only mode. Reuse the existing
    unsent BUY pair check for symbol, price, stop, fees paid and venue identity.
    This is concordance, not authentication of attempt identity, admission
    economics or dispatch.
    """
    rows = _capacity_history_locked(db, expected_catalog)
    if any(row[1:3] != (session, policy) for row in rows):
        raise ValueError(_ERROR)
    reserved = sorted((row[3], row[5]) for row in rows)
    orders = tuple(db.execute(
        "SELECT client_order_id,qty,session_id,side,status,filled,"
        "broker_order_id,terminal_reason FROM main.orders "
        "ORDER BY client_order_id LIMIT ?", (_MAX_EFFECTS + 1,)))
    holds = tuple(db.execute(
        "SELECT id,qty,status,filled FROM main.buy_intents ORDER BY id LIMIT ?",
        (_MAX_EFFECTS + 1,)))
    if (len(orders) != len(reserved) or len(holds) != len(reserved)
            or any(type(row[1]) is not int or row[2:] !=
                   (session, "BUY", "CREATED", 0, None, None) for row in orders)
            or any(type(row[1]) is not int or row[2:] !=
                   ("OPEN", 0) for row in holds)
            or [row[:2] for row in orders] != reserved
            or [row[:2] for row in holds] != reserved):
        raise ValueError(_ERROR)

    # A matching quantity is insufficient if independently valid book and
    # ledger writes describe different instruments or protective prices.
    # Reuse the canonical pair check even if the caller did not invoke the
    # dedicated typed admission helper that normally installs this invariant.
    from ._local_buy_admission import _require_existing_open_buy_pairs
    from ._financial_transaction import FinancialTransactionError
    from .orders import OrderLedger
    from .broker._local_venue_lifecycle import _LocalVenueLifecycle
    ledger = OrderLedger.__new__(OrderLedger)
    ledger._db = db
    ledger._session = session
    try:
        _require_existing_open_buy_pairs(
            db, ledger, _LocalVenueLifecycle(db), session)
    except FinancialTransactionError as exc:
        raise ValueError(_ERROR) from exc


def _require_first_full_buy_settlement_predecessor_locked(
        db, expected_catalog, *, scope, revision, prior, source,
        trusted_source_digest, quantities, trusted_capacity_digest,
        trusted_admission_request):
    """Read-only predecessor gate for a restricted first full-BUY successor.

    Run under the common writer BEFORE the provisional successor receipt.
    Source is the independently pinned *proposed* two-event synthetic
    successor, not proof that acceptance or a fill already occurred.
    Require the sole existing admission and exact original share obligation.
    Return immutable reservation history for a later commit postcondition.
    No source authentication, receipt append, venue mutation, capacity
    credit, dispatch, settlement execution or recovery is granted here.
    """
    if (not db.in_transaction or type(revision) is not int or revision != 1
            or type(scope) is not tuple or len(scope) != 5
            or type(source) is not tuple or len(source) != 2
            or any(type(row) is not tuple or len(row) != 7 for row in source)
            or source[0][4] != "ACCEPTED" or source[1][4] != "FILLED"
            or source[0][2:4] != source[1][2:4]
            or type(quantities) is not tuple or len(quantities) != 2
            or quantities[0] != quantities[1]):
        raise ValueError(_ERROR)
    if not _require_capacity_participation_locked(db, expected_catalog):
        raise ValueError(_ERROR)
    receipts = _receipt_history_locked(db, expected_catalog)
    reservations = _capacity_history_locked(db, expected_catalog)
    if (len(receipts) != 1 or len(reservations) != 1
            or receipts[0][6] != _digest(trusted_admission_request)
            or reservations[0][:6] != (
                1, scope[3], scope[4], *source[0][2:4], quantities[0])):
        raise ValueError(_ERROR)
    _require_admission_participation_locked(
        db, expected_catalog, ((1, trusted_admission_request),))
    _require_created_buy_capacity_locked(
        db, expected_catalog, session=scope[3], policy=scope[4])
    # This first lifecycle must not silently incorporate unrelated venue,
    # fill or cursor history. Generalized multi-order settlement is separate.
    for table in ("local_venue_order_v1", "local_venue_fill_v1",
                  "local_venue_lifecycle_v1", "local_settlement_cursor_v1",
                  "order_fills", "hypothetical_fills", "hypothetical_sells"):
        if db.execute("SELECT 1 FROM main." + table + " LIMIT 1").fetchone():
            raise ValueError(_ERROR)
    if _require_settlement_reservation_coverage_locked(
            db, expected_catalog, scope=scope, revision=revision, prior=prior,
            source=source, trusted_source_digest=trusted_source_digest,
            quantities=quantities, prospective=(),
            trusted_capacity_digest=trusted_capacity_digest) != (0, 0):
        raise ValueError(_ERROR)
    _require_reserved_capacity_locked(db, expected_catalog)
    return reservations


def _first_full_buy_settlement_request_digest(
        *, operation, scope, revision, prior, source, trusted_source_digest,
        quantities, trusted_capacity_digest, trusted_admission_request):
    """Domain-separated request for one exact first full-BUY successor.

    Pins are supplied by an independent owner, not authenticated here.
    Bind the original admission, predecessor commitment and proposed full
    source (including economic payload digests) to one capacity witness.
    No new admission, recovery, dispatch or financial write is authorized.
    """
    from ._settlement_effect_projection import _verify_quantity_capacity

    # This first-lifecycle successor has one reserved operation identifier.
    # The registry currently stores an opaque operation string, not a kind.
    if (type(operation) is not str or operation != "settle"
            or type(revision) is not int or revision != 1
            or type(source) is not tuple or len(source) != 2
            or any(type(row) is not tuple or len(row) != 7 for row in source)
            or source[0][4] != "ACCEPTED" or source[1][4] != "FILLED"
            or source[0][2:4] != source[1][2:4]
            or type(quantities) is not tuple or len(quantities) != 2
            or any(type(q) is not int or q <= 0 for q in quantities)
            or quantities[0] != quantities[1]):
        raise ValueError(_ERROR)
    if _verify_quantity_capacity(
            trusted_capacity_digest=trusted_capacity_digest, scope=scope,
            revision=revision, prior=prior, source=source,
            trusted_source_digest=trusted_source_digest, quantities=quantities,
            prospective=()) != (0, 0):
        raise ValueError(_ERROR)
    return _hash(b"alphora-first-full-buy-settlement-request-v1\0", (
        _identity(operation), scope, revision, _digest(prior),
        _digest(trusted_admission_request), _digest(trusted_source_digest),
        quantities, _digest(trusted_capacity_digest)))


def _require_pinned_first_full_buy_settlement_locked(
        db, expected_catalog, *, operation, trusted_request_digest, **evidence):
    """Verify a separately supplied successor request before the receipt.

    A future protected writer must call this under its common transaction,
    bind the same digest to its staged fence and receipt, and enforce exact
    successor postconditions. This helper does not permit any mutation or
    replace the current admission-only final predicate.
    """
    if (_first_full_buy_settlement_request_digest(operation=operation, **evidence)
            != _digest(trusted_request_digest)):
        raise ValueError(_ERROR)
    return _require_first_full_buy_settlement_predecessor_locked(
        db, expected_catalog, **evidence)


def _require_staged_first_full_buy_settlement_locked(
        db, expected_catalog, *, fence, trusted_request_digest, **evidence):
    """Bind the typed successor to an already checked common-owner fence.

    Call immediately after the common owner's unconsumed-fence check and
    BEFORE appending a successor receipt. This checks consistency only:
    the original enrollment and request must be independently authenticated.
    It neither consumes the registry attempt nor authorizes settlement.
    No callback, receipt, or financial mutation is performed here.
    """
    from ._financial_operation_registry import _StagedCommitFence

    if (not db.in_transaction or type(fence) is not _StagedCommitFence
            or fence._used or fence._bound_db is not db
            or fence._expected_enrollment is None
            or fence._expected_catalog != expected_catalog
            or fence._trusted_request_digest != _digest(trusted_request_digest)):
        raise ValueError(_ERROR)
    scope = evidence.get("scope")
    if (type(scope) is not tuple or len(scope) != 5
            or fence._identity != scope[:3]
            or fence._state[:3] != (
                evidence.get("revision"), evidence.get("prior"), "settle")
            or fence._prior_receipts != _receipt_history_locked(db, expected_catalog)):
        raise ValueError(_ERROR)
    fence._require_connection(db)
    return _require_pinned_first_full_buy_settlement_locked(
        db, expected_catalog, operation="settle",
        trusted_request_digest=trusted_request_digest, **evidence)
