"""Restricted V3 financial-side successor receipt evidence.

Provision the table from trusted reference code before enrollment. No runtime
migration, finalization, authentication, or permission to execute. Append only
inside the common owner's financial transaction (as a registered component).
The staged successor commitment must include this row; storing that successor
digest in the row would introduce a circular commitment.
"""
from ._financial_operation_registry import _advanceable_revision, _digest
from ._independent_veto_prepare import _identity

_RECEIPT_ERROR = "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"
_RECEIPT_DDL = """CREATE TABLE financial_operation_receipts_v1 (
    successor INTEGER PRIMARY KEY CHECK (successor>0),
    portfolio TEXT NOT NULL,
    authority TEXT NOT NULL,
    epoch TEXT NOT NULL,
    operation TEXT NOT NULL UNIQUE,
    prior TEXT NOT NULL,
    request_digest TEXT NOT NULL
)"""


def _receipt_row(*, portfolio, authority, epoch, revision, prior, operation,
                 request_digest):
    portfolio, authority, epoch, operation = map(
        _identity, (portfolio, authority, epoch, operation))
    if portfolio == authority:
        raise ValueError(_RECEIPT_ERROR)
    return (_advanceable_revision(revision) + 1, portfolio, authority, epoch,
            operation, _digest(prior), _digest(request_digest))


def _receipt_history_locked(db, expected_catalog):
    """Read exact single-epoch history on the caller's transaction.

    No epoch rollover is supported by this receipt format; do not truncate
    history or re-enroll to clear outstanding obligations. Not authorization.
    """
    from ._financial_preflight import _catalog, _COMMITMENT_MAX_ROWS

    if (expected_catalog is None or not db.in_transaction
            or db.row_factory is not None or db.text_factory is not str
            or [row[1] for row in db.execute("PRAGMA database_list")] != ["main"]
            or _catalog(db) != expected_catalog
            or ("table", "financial_operation_receipts_v1",
                "financial_operation_receipts_v1", _RECEIPT_DDL)
            not in expected_catalog[2]):
        raise ValueError(_RECEIPT_ERROR)
    rows = tuple(db.execute(
        "SELECT successor,portfolio,authority,epoch,operation,prior,request_digest "
        "FROM main.financial_operation_receipts_v1 ORDER BY successor LIMIT ?",
        (_COMMITMENT_MAX_ROWS + 1,)))
    if len(rows) > _COMMITMENT_MAX_ROWS:
        raise ValueError(_RECEIPT_ERROR)
    seen = set()
    for i, row in enumerate(rows, 1):
        successor, portfolio, authority, epoch, operation, prior, request = row
        if (type(successor) is not int or successor != i
                or row != _receipt_row(portfolio=portfolio, authority=authority,
                                       epoch=epoch, revision=i-1, prior=prior,
                                       operation=operation, request_digest=request)
                or operation in seen
                or row[1:4] != rows[0][1:4]):
            raise ValueError(_RECEIPT_ERROR)
        seen.add(operation)
    return rows


def _append_receipt_locked(db, expected_catalog, **identity):
    """Append one unique successor; a duplicate is never a new mutation.

    The caller owns rollback if anything raises. The result is provisional
    until financial COMMIT and protected reconciliation; no blind retry.
    """
    row = _receipt_row(**identity)
    old = _receipt_history_locked(db, expected_catalog)
    if (row[0] != len(old) + 1 or any(r[4] == row[4] for r in old)
            or (old and old[0][1:4] != row[1:4])):
        raise ValueError(_RECEIPT_ERROR)
    before = db.total_changes
    cursor = db.execute(
        "INSERT INTO main.financial_operation_receipts_v1 "
        "(successor,portfolio,authority,epoch,operation,prior,request_digest) "
        "VALUES (?,?,?,?,?,?,?)", row)
    if (cursor.rowcount != 1 or db.total_changes - before != 1
            or _receipt_history_locked(db, expected_catalog) != old + (row,)):
        raise ValueError(_RECEIPT_ERROR)
    return row

def _require_successor_receipt_capacity_locked(
        db, expected_catalog, *, outstanding_receipts,
        other_additional_rows, other_additional_encoded_bytes,
        other_max_cell_units):
    """Bound mandatory append-only receipt growth on the common writer.

    Derive the receipt portion from the validated current history and the
    actual receipt wire domain, not a caller-supplied byte estimate. Charge
    the eight-byte framing for every row and table-count digit growth.
    Other budgets must cover ALL remaining effects, halt writes, other
    tables' framing and maximum absolute future TEXT/BLOB cell lengths,
    including replacement values. No deletion credit. The protected owner
    must derive these bounds and reserve them durably before admission.
    This read-only prerequisite does not authenticate or authorize recovery.
    """
    from ._financial_preflight import (
        _COMMITMENT_MAX_ROWS, _COMMITMENT_MAX_CELL_UNITS,
        _commitment_row, _require_financial_capacity_locked,
    )

    if (type(outstanding_receipts) is not int or outstanding_receipts < 1
            or any(type(n) is not int or n < 0 for n in (
                other_additional_rows, other_additional_encoded_bytes,
                other_max_cell_units))):
        raise ValueError("FINANCIAL_CAPACITY_ENVELOPE_INVALID")
    if (outstanding_receipts > _COMMITMENT_MAX_ROWS
            or other_max_cell_units > _COMMITMENT_MAX_CELL_UNITS):
        raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")
    history = _receipt_history_locked(db, expected_catalog)
    current = len(history)
    last = current + outstanding_receipts
    if last > _COMMITMENT_MAX_ROWS:
        raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")
    # _identity allows only 128 ASCII alphanumeric/hyphen/underscore
    # characters (no JSON escapes); _digest is exactly 64 lowercase hex.
    # The largest successor integer bounds every earlier row's encoding.
    worst_row = _receipt_row(
        portfolio="p" * 128, authority="a" * 128, epoch="e" * 128,
        operation="o" * 128, revision=last - 1, prior="0" * 64,
        request_digest="f" * 64)
    framed_bytes = (outstanding_receipts * (8 + len(_commitment_row(worst_row)))
                    + len(str(last)) - len(str(current)))
    return _require_financial_capacity_locked(
        db, expected_catalog,
        additional_rows=outstanding_receipts + other_additional_rows,
        additional_encoded_bytes=framed_bytes + other_additional_encoded_bytes)


def _verify_posted_receipt_evidence(history, scope, source, posted, witnesses,
                                    *, trusted_loss):
    """Structural v2 request linkage, not authenticated settlement.

    Witness: (successor, loss, source_count, end). Reconstruct each request
    using its historical source prefix, receipt operation and predecessor.
    The protected owner must supply the independently authenticated registry
    LOSS pin, not derive it from the witnesses or the financial store. This
    function checks concordance only; it cannot authenticate the pin.
    """
    from ._settlement_effect_projection import (
        _project_source, _contiguous_recovery_digest,
    )
    from ._settlement_request_evidence import _effect_prefix_digest

    if type(witnesses) is not tuple or len(witnesses) > len(posted):
        raise ValueError(_RECEIPT_ERROR)
    start = last_receipt = last_source = 0
    if posted and trusted_loss is None:
        raise ValueError(_RECEIPT_ERROR)
    if trusted_loss is not None:
        _identity(trusted_loss)
    for witness in witnesses:
        if type(witness) is not tuple or len(witness) != 4:
            raise ValueError(_RECEIPT_ERROR)
        successor, loss, source_count, end = witness
        if (any(type(n) is not int for n in (successor, source_count, end))
                or not last_receipt < successor <= len(history)
                or not last_source <= source_count <= len(source)
                or not start < end <= len(posted)):
            raise ValueError(_RECEIPT_ERROR)
        # V3 LOSS is sticky for the lifetime of an enrolled epoch. Even
        # individually matching receipt digests cannot justify capacity
        # credit for mutually contradictory LOSS histories.
        _identity(loss)
        if loss != trusted_loss:
            raise ValueError(_RECEIPT_ERROR)
        row = history[successor - 1]
        historical_source = source[:source_count]
        pin, historical_effects = _project_source(
            scope=scope, source=historical_source)
        if historical_effects[:end] != posted[:end]:
            raise ValueError(_RECEIPT_ERROR)
        expected = _contiguous_recovery_digest(
            scope=scope, revision=successor - 1, prior=row[5],
            loss=loss, operation=row[4], source=historical_source,
            trusted_source_digest=pin, posted=posted[:start],
            trusted_prefix_digest=_effect_prefix_digest(posted[:start]),
            end=end)
        if expected != row[6]:
            raise ValueError(_RECEIPT_ERROR)
        start, last_receipt, last_source = end, successor, source_count
    if start != len(posted):
        raise ValueError(_RECEIPT_ERROR)


def _require_recovery_receipt_capacity_locked(
        db, expected_catalog, *, scope, revision, prior, source,
        trusted_source_digest, quantities, prospective, trusted_capacity_digest,
        posted, trusted_prefix_digest, other_operation_receipts,
        other_additional_rows, other_additional_encoded_bytes,
        other_max_cell_units, posted_receipts=(), trusted_loss=None):
    """Compose recovery count evidence with the actual financial predecessor.

    Charge ALL accepted but unposted effects, even terminal effects with zero
    remaining shares, as well as future effects. Budget one successor receipt
    per effect (a conservative bound only for a reviewed protocol that posts
    each effect at most once), one per prospective admission and at least one
    additional safety receipt. Other operation receipts must include all
    additional protocol operations (including dispatch/reconciliation/marks),
    not just the safety receipt. Other row/byte/cell budgets are still required.
    Pins and budgets must be independently authenticated by the enrolled owner.
    Posted intervals need ordered receipt-bound v2 witnesses, not just a
    matching prefix hash or unrelated receipt. Credit requires a supplied
    LOSS pin matching every witness; the owner must authenticate that pin.
    Mixed-epoch history is not supported by this single-scope recovery check.
    No reservation, authorization, or financial mutation is performed here.
    """
    from ._settlement_effect_projection import (
        _verify_effect_projection, _verify_quantity_capacity,
    )
    from ._settlement_request_evidence import _history, _effect_prefix_digest
    from ._financial_preflight import _financial_state_commitment_locked

    if type(other_operation_receipts) is not int or other_operation_receipts < 1:
        raise ValueError("FINANCIAL_CAPACITY_ENVELOPE_INVALID")
    history = _receipt_history_locked(db, expected_catalog)
    if (type(revision) is not int or revision != len(history)
            or any(receipt[1:4] != scope[:3] for receipt in history)
            or _financial_state_commitment_locked(db, expected_catalog)
            != _digest(prior)):
        raise ValueError(_RECEIPT_ERROR)
    _, future_effects = _verify_quantity_capacity(
        scope=scope, revision=revision, prior=prior, source=source,
        trusted_source_digest=trusted_source_digest, quantities=quantities,
        prospective=prospective, trusted_capacity_digest=trusted_capacity_digest)
    effects = _verify_effect_projection(
        scope=scope, source=source, trusted_source_digest=trusted_source_digest)
    posted = _history(posted)
    if (len(posted) > len(effects)
            or effects[:len(posted)] != posted
            or _effect_prefix_digest(posted) != _digest(trusted_prefix_digest)):
        raise ValueError(_RECEIPT_ERROR)
    _verify_posted_receipt_evidence(
        history, scope, source, posted, posted_receipts, trusted_loss=trusted_loss)
    # A receipt-bearing store with durable reservations must not earn credit
    # for a settlement that predates enrollment of any accepted order in its
    # claimed historical source. Receipt-only fixtures cannot establish this
    # relationship; the runtime owner still must authenticate all supplied pins.
    from ._financial_capacity_reservation import (
        _CAPACITY_DDL, _capacity_history_locked,
        _require_settlement_reservation_coverage_locked,
    )
    if ("table", "financial_capacity_reservations_v1",
            "financial_capacity_reservations_v1", _CAPACITY_DDL) in expected_catalog[2]:
        _require_settlement_reservation_coverage_locked(
            db, expected_catalog, scope=scope, revision=revision, prior=prior,
            source=source, trusted_source_digest=trusted_source_digest,
            quantities=quantities, prospective=prospective,
            trusted_capacity_digest=trusted_capacity_digest)
        enrolled = {(row[3], row[4]): row[0]
                    for row in _capacity_history_locked(db, expected_catalog)}
        checked_source = 0
        for successor, _, source_count, _ in posted_receipts:
            for event in source[checked_source:source_count]:
                if (event[4] == "ACCEPTED"
                        and enrolled[event[2:4]] >= successor):
                    raise ValueError(_RECEIPT_ERROR)
            checked_source = source_count
    outstanding = len(effects) - len(posted) + future_effects
    receipt_count = outstanding + len(prospective) + other_operation_receipts
    return _require_successor_receipt_capacity_locked(
        db, expected_catalog, outstanding_receipts=receipt_count,
        other_additional_rows=other_additional_rows,
        other_additional_encoded_bytes=other_additional_encoded_bytes,
        other_max_cell_units=other_max_cell_units)
