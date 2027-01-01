"""V3 durable segment receipt storage, not authorization or activation.

A new trusted genesis may select this catalog. Legacy operational owners
must continue rejecting it. The common owner must authenticate predecessor
and successor pins, prove actual opening valuation and economic conservation,
reserve emergency capacity, and recover the terminal witness before any
runtime rollout. No migration or automatic recovery.
"""
from dataclasses import astuple
import json

from ._receipt_transition_v2 import _ReceiptV2, _MAX_HISTORY
from ._session_segment_history import _SessionBoundaryV3, _verify_segment_history

_NAME = "financial_operation_receipts_v3"
_ERROR = "V3_SEGMENT_RECEIPT_PERSISTENCE_UNVERIFIED"
_DDL = """CREATE TABLE financial_operation_receipts_v3 (
    successor INTEGER PRIMARY KEY CHECK(successor>0),
    instance TEXT NOT NULL UNIQUE,
    evidence TEXT NOT NULL
)"""
_MAX_EVIDENCE = 4096
# Both V2 and V3 instances obey the canonical ASCII identifier contract.
_MAX_INSTANCE = 128


def _require_segment_catalog(catalog):
    entries = tuple(row for row in catalog[2]
                    if any(value.lower().startswith("financial_operation_receipts_")
                           for value in row[1:3]))
    if (("table", _NAME, _NAME, _DDL) not in entries
            or len(entries) != 2
            or ("index", "sqlite_autoindex_financial_operation_receipts_v3_1",
                _NAME, None) not in entries):
        raise ValueError(_ERROR)


def _install_segment_receipts_locked(db):
    from ._financial_preflight import _catalog
    if not db.in_transaction:
        raise ValueError(_ERROR)
    db.execute(_DDL)
    _require_segment_catalog(_catalog(db))
    if db.execute("SELECT 1 FROM main.financial_operation_receipts_v3 "
                  "LIMIT 1").fetchone() is not None:
        raise ValueError(_ERROR)


def _encode(row):
    if type(row) is _SessionBoundaryV3:
        tag = "boundary-v3"
    elif type(row) is _ReceiptV2:
        tag = "observation-or-order-v2"
    else:
        raise ValueError(_ERROR)
    wire = json.dumps((tag, astuple(row)), ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False)
    if len(wire) > _MAX_EVIDENCE:
        raise ValueError(_ERROR)
    return wire


def _decode(raw):
    if type(raw) is not str or not raw.isascii() or not 0 < len(raw) <= _MAX_EVIDENCE:
        raise ValueError(_ERROR)
    try:
        tag, fields = json.loads(raw)
        if type(fields) is not list:
            raise ValueError(_ERROR)
        if tag == "boundary-v3":
            row = _SessionBoundaryV3(*fields)
        elif tag == "observation-or-order-v2":
            if type(fields[0]) is not list:
                raise ValueError(_ERROR)
            row = _ReceiptV2(tuple(fields[0]), *fields[1:])
        else:
            raise ValueError(_ERROR)
        if _encode(row) != raw:
            raise ValueError(_ERROR)
        return row
    except (TypeError, ValueError, IndexError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc


def _segment_history_locked(db, expected_catalog, *, pins):
    """Read a bounded durable history against independent owner pins."""
    from ._financial_preflight import _catalog
    if (not db.in_transaction or db.row_factory is not None
            or db.text_factory is not str
            or [row[1] for row in db.execute("PRAGMA database_list")] != ["main"]
            or _catalog(db) != expected_catalog):
        raise ValueError(_ERROR)
    _require_segment_catalog(expected_catalog)
    history = []
    # TEXT length stops at NUL in SQLite; never fetch either untrusted
    # string before checking its storage class and complete byte length.
    for n, itype, isize, etype, esize in db.execute(
            "SELECT successor,typeof(instance),length(CAST(instance AS BLOB)),"
            "typeof(evidence),length(CAST(evidence AS BLOB)) "
            "FROM main.financial_operation_receipts_v3 ORDER BY successor LIMIT ?",
            (_MAX_HISTORY + 1,)):
        if (len(history) >= _MAX_HISTORY or n != len(history) + 1
                or itype != "text" or etype != "text"
                or type(isize) is not int or not 0 < isize <= _MAX_INSTANCE
                or type(esize) is not int or not 0 < esize <= _MAX_EVIDENCE):
            raise ValueError(_ERROR)
        instance, raw = db.execute(
            "SELECT instance,evidence FROM main.financial_operation_receipts_v3 "
            "WHERE successor=?", (n,)).fetchone()
        row = _decode(raw)
        if row.successor != n or row.instance != instance:
            raise ValueError(_ERROR)
        history.append(row)
    result = tuple(history)
    _verify_segment_history(result, **pins)
    return result


class _V3ObservedLoss(ValueError):
    """A provisional observation reached LOSS; outer owner must latch veto."""


def _stage_v3_positive_observation_locked(
        db, expected_catalog, *, candidate, predecessor_pins, successor_pins,
        pinned_full_prior, pinned_full_expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt,
        reconciled, marks_verified):
    """Stage real checkpoint and V3 receipt DML together, without committing.

    Restricted observation-only slice for a future authenticated registry
    owner holding BEGIN IMMEDIATE. No runtime admission, order settlement,
    rollover, or authority to publish a terminal witness. Both pin sets,
    valuation, policy and full commitments must be authenticated externally.
    A caught error aborts the entire transaction; LOSS requires independent
    durable veto publication before any work can resume.
    """
    from ._financial_preflight import (
        _financial_state_evidence_locked, _financial_state_commitment_locked,
        _require_financial_capacity_locked, _COMMITMENT_MAX_ROWS,
        _COMMITMENT_MAX_ENCODED_BYTES,
    )
    from ._financial_transaction import _recover_failed_write
    from ._receipt_transition_v2 import _validate
    from ._session_segment_history import _verify_segment_append_capacity
    from .session_equity import SessionEquityCheckpoint

    if not db.in_transaction:
        raise ValueError(_ERROR)
    try:
        _validate(candidate)
        if candidate.kind != "observe-mark":
            raise ValueError(_ERROR)
        history = _segment_history_locked(db, expected_catalog, pins=predecessor_pins)
        # Until actual settlement/capacity ownership is integrated, do not
        # stage against histories with orders or session boundaries.
        if any(type(row) is not _ReceiptV2 or row.kind != "observe-mark"
               for row in history):
            raise ValueError(_ERROR)
        for key in ("genesis_scope", "genesis_session_revision", "policy_revision",
                    "genesis", "economic_genesis", "origin_history_receipt"):
            if predecessor_pins[key] != successor_pins[key]:
                raise ValueError(_ERROR)
        def content():
            return tuple(_financial_state_evidence_locked(
                db, expected_catalog, domain=domain)[0]
                for domain in ("receipt-content-v3", "receipt-economics-v3"))

        full, rows, encoded = _financial_state_evidence_locked(db, expected_catalog)
        prior, economics = content()
        if (full != pinned_full_prior or pinned_full_expected == full
                or (prior, economics) != (predecessor_pins["pinned_head"],
                                          predecessor_pins["pinned_economic_head"])
                or (candidate.prior, candidate.economic_prior) != (prior, economics)):
            raise ValueError(_ERROR)
        # Reserve conservative logical commitment headroom for a future
        # emergency mark and halt event, not physical disk space or a durable
        # settlement reservation. Runtime remains disabled.
        emergency_rows, emergency_bytes = 2, 16384
        _verify_segment_append_capacity(
            history, candidate, available_rows=_COMMITMENT_MAX_ROWS - rows,
            available_wire_bytes=_COMMITMENT_MAX_ENCODED_BYTES - encoded,
            emergency_rows=emergency_rows, emergency_wire_bytes=emergency_bytes,
            **successor_pins)
        checkpoint = SessionEquityCheckpoint(db)
        before = checkpoint._snapshot_in_transaction()
        if (before.halted or before.permanent_veto_reason is not None
                or before.policy_receipt != expected_policy_receipt
                or before.revision != expected_checkpoint_revision
                or before.session_id != candidate.scope[3]):
            raise ValueError(_ERROR)
        state = checkpoint._observe_in_transaction(
            session_id=candidate.scope[3], equity=equity, receipt=mark_receipt,
            expected_revision=expected_checkpoint_revision,
            reconciled=reconciled, marks_verified=marks_verified)
        if state.halted and state.permanent_veto_reason is None:
            raise _V3ObservedLoss(_ERROR)
        if state.halted or state.permanent_veto_reason is not None:
            raise ValueError(_ERROR)
        if content() != (candidate.expected, candidate.economic_expected):
            raise ValueError(_ERROR)
        if _segment_history_locked(db, expected_catalog, pins=predecessor_pins) != history:
            raise ValueError(_ERROR)
        wire = _encode(candidate)
        changes = db.total_changes
        result = db.execute(
            "INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
            (candidate.successor, candidate.instance, wire))
        if (result.rowcount != 1 or db.total_changes - changes != 1
                or _segment_history_locked(db, expected_catalog, pins=successor_pins)
                   != history + (candidate,)
                or content() != (candidate.expected, candidate.economic_expected)):
            raise ValueError(_ERROR)
        full_after, _, _ = _require_financial_capacity_locked(
            db, expected_catalog, additional_rows=emergency_rows,
            additional_encoded_bytes=emergency_bytes)
        if full_after != pinned_full_expected:
            raise ValueError(_ERROR)
        return state
    except BaseException as original:
        _recover_failed_write(db, original)
        raise
