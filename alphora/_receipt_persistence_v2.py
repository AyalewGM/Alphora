"""Durable typed observation receipt prototype, not operational authority.

The full registry commitment includes every row; V2 receipt prior/expected
use a distinct content domain to avoid a circular hash. No migration,
enrollment, authorization, order admission, or automatic recovery.
Existing owners reject V2 until an independently reviewed typed fence,
finalizer, valuation and capacity protocol are implemented.
"""
from ._receipt_transition_v2 import _ReceiptV2, _validate, _MAX_HISTORY

_NAME = "financial_operation_receipts_v2"
_PREFIX = "financial_operation_receipts_"
_ERROR = "V2_RECEIPT_PERSISTENCE_UNVERIFIED"


class _V2ObservedLoss(ValueError):
    """Fresh caller-verified mark crossed the checkpoint loss floor.

    Not a durable halt receipt: the enclosing financial transaction rolls
    back. Only the protected owner may publish the independent veto.
    """


_RECEIPT_V2_DDL = """CREATE TABLE financial_operation_receipts_v2 (
    successor INTEGER PRIMARY KEY CHECK (successor>0),
    portfolio TEXT NOT NULL,
    authority TEXT NOT NULL,
    epoch TEXT NOT NULL,
    session TEXT NOT NULL,
    session_revision INTEGER NOT NULL,
    policy_revision INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind='observe-mark'),
    instance TEXT NOT NULL UNIQUE,
    request_digest TEXT NOT NULL,
    content_prior TEXT NOT NULL,
    content_expected TEXT NOT NULL,
    economic_prior TEXT NOT NULL,
    economic_expected TEXT NOT NULL
)"""


def _entries(catalog):
    return tuple(row for row in catalog[2]
                 if any(value.lower().startswith(_PREFIX) for value in row[1:3]))


def _reject_unsupported_receipt_catalog(catalog):
    if any(row[2] != "financial_operation_receipts_v1" for row in _entries(catalog)):
        raise ValueError("FINANCIAL_RECEIPT_VERSION_UNSUPPORTED")


def _require_v2_catalog(catalog):
    entries = _entries(catalog)
    if (("table", _NAME, _NAME, _RECEIPT_V2_DDL) not in entries
            or any(table != _NAME or
                   (name != _NAME and not name.startswith("sqlite_autoindex_"))
                   for _, name, table, _ in entries)):
        raise ValueError(_ERROR)


def _values(row):
    _validate(row)
    if row.kind != "observe-mark":
        raise ValueError(_ERROR)
    return (row.successor, *row.scope, row.session_revision,
            row.policy_revision, row.kind, row.instance, row.request_digest,
            row.prior, row.expected, row.economic_prior, row.economic_expected)


def _decode(values):
    n, p, a, e, s, sr, pr, kind, instance, request, prior, expected, ep, ee = values
    row = _ReceiptV2((p, a, e, s), sr, pr, n, kind, instance, request,
                     prior, expected, ep, ee)
    if _values(row) != values:
        raise ValueError(_ERROR)
    return row


def _v2_history_locked(db, expected_catalog):
    from ._financial_preflight import _catalog
    if (not db.in_transaction or db.row_factory is not None
            or db.text_factory is not str
            or [r[1] for r in db.execute("PRAGMA database_list")] != ["main"]
            or _catalog(db) != expected_catalog):
        raise ValueError(_ERROR)
    _require_v2_catalog(expected_catalog)
    rows = tuple(db.execute(
        "SELECT successor,portfolio,authority,epoch,session,session_revision,"
        "policy_revision,kind,instance,request_digest,content_prior,"
        "content_expected,economic_prior,economic_expected "
        "FROM main.financial_operation_receipts_v2 ORDER BY successor LIMIT ?",
        (_MAX_HISTORY + 1,)))
    if len(rows) > _MAX_HISTORY:
        raise ValueError(_ERROR)
    history = tuple(_decode(row) for row in rows)
    seen = set()
    for i, row in enumerate(history, 1):
        if (row.successor != i or row.instance in seen or
                (i > 1 and (
                    (row.scope, row.session_revision, row.policy_revision)
                    != (history[0].scope, history[0].session_revision,
                        history[0].policy_revision)
                    or row.prior != history[i-2].expected
                    or row.economic_prior != history[i-2].economic_expected))):
            raise ValueError(_ERROR)
        seen.add(row.instance)
    return history


def _v2_content_and_economics_locked(db, expected_catalog):
    from ._financial_preflight import _financial_state_evidence_locked
    return tuple(_financial_state_evidence_locked(db, expected_catalog, domain=d)[0]
                 for d in ("receipt-content-v2", "receipt-economics-v2"))


def _append_v2_observation_locked(db, expected_catalog, *, candidate,
                                  pinned_history, pinned_content, pinned_economics):
    """Append following checkpoint mutation within the same transaction.

    The future common owner must independently establish full predecessor
    commitment, actual valuation, deadline, capacity and expected successor.
    Roll back the ENTIRE owner on failure. This verifies structural storage
    and prefix equality, not authenticity or authority.
    """
    from ._financial_preflight import _financial_state_commitment_locked
    values = _values(candidate)
    old = _v2_history_locked(db, expected_catalog)
    if (type(pinned_history) is not tuple or old != pinned_history
            or len(old) >= _MAX_HISTORY or candidate.successor != len(old) + 1
            or any(row.instance == candidate.instance for row in old)
            or candidate.prior != pinned_content
            or candidate.economic_prior != pinned_economics
            or (old and (candidate.scope, candidate.session_revision,
                         candidate.policy_revision, candidate.prior,
                         candidate.economic_prior)
                != (old[-1].scope, old[-1].session_revision,
                    old[-1].policy_revision, old[-1].expected,
                    old[-1].economic_expected))):
        raise ValueError(_ERROR)
    current = _v2_content_and_economics_locked(db, expected_catalog)
    if current != (candidate.expected, candidate.economic_expected):
        raise ValueError(_ERROR)
    _financial_state_commitment_locked(db, expected_catalog)
    changes = db.total_changes
    result = db.execute(
        "INSERT INTO main.financial_operation_receipts_v2 VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
    if (result.rowcount != 1 or db.total_changes - changes != 1
            or _v2_history_locked(db, expected_catalog) != old + (candidate,)
            or _v2_content_and_economics_locked(db, expected_catalog) != current):
        raise ValueError(_ERROR)
    _financial_state_commitment_locked(db, expected_catalog)
    return candidate


def _stage_v2_positive_observation_locked(
        db, expected_catalog, *, candidate, pinned_full_prior,
        pinned_full_expected, equity, mark_receipt, expected_checkpoint_revision,
        reconciled, marks_verified):
    """Stage checkpoint + receipt as one provisional financial owner effect.

    Only for a future authenticated, serialized owner holding BEGIN IMMEDIATE.
    The full pins and mark must be independently authenticated by that owner;
    this prototype neither establishes authority nor commits. Never route a
    LOSS observation here: independent durable veto publication and its
    recovery protocol are required first. Existing V1 owners still reject V2.
    Any failed stage aborts the *entire* transaction, not just the receipt
    insertion, even if the caller catches the exception.
    """
    from ._financial_preflight import _financial_state_commitment_locked
    from ._financial_transaction import _recover_failed_write
    from .session_equity import SessionEquityCheckpoint

    if not db.in_transaction:
        raise ValueError(_ERROR)
    try:
        _values(candidate)
        history = _v2_history_locked(db, expected_catalog)
        prior, economics = _v2_content_and_economics_locked(db, expected_catalog)
        if (_financial_state_commitment_locked(db, expected_catalog) != pinned_full_prior
                or candidate.prior != prior or candidate.economic_prior != economics
                or candidate.successor != len(history) + 1
                or any(row.instance == candidate.instance for row in history)):
            raise ValueError(_ERROR)
        checkpoint = SessionEquityCheckpoint(db)
        before = checkpoint._snapshot_in_transaction()
        if before.halted or before.permanent_veto_reason is not None:
            raise ValueError(_ERROR)
        state = checkpoint._observe_in_transaction(
            session_id=candidate.scope[3], equity=equity, receipt=mark_receipt,
            expected_revision=expected_checkpoint_revision,
            reconciled=reconciled, marks_verified=marks_verified)
        if state.halted and state.permanent_veto_reason is None:
            raise _V2ObservedLoss(_ERROR)
        if state.halted or state.permanent_veto_reason is not None:
            raise ValueError(_ERROR)
        _append_v2_observation_locked(
            db, expected_catalog, candidate=candidate, pinned_history=history,
            pinned_content=prior, pinned_economics=economics)
        if _financial_state_commitment_locked(db, expected_catalog) != pinned_full_expected:
            raise ValueError(_ERROR)
        return state
    except BaseException as original:
        _recover_failed_write(db, original)
        raise
