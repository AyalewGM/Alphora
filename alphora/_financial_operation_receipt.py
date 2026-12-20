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
    """Read exact history on the caller's transaction, not an authorization."""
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
                or row[1:3] != rows[0][1:3]):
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
            or (old and old[0][1:3] != row[1:3])):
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
