"""Restricted same-session V3 observation owner fence; not runtime authorization.

The caller must independently authenticate the original enrollment, catalog,
full and segment pins, valuation evidence and same-invocation deadline.
No externally authenticated enrollment provider, settlement, rollover,
resumed PENDING write or dispatch path is supplied here.
A consumed attempt is quarantined until exact typed terminal reconciliation.
Neither a terminal record nor this module authorizes runtime admission. All participating writers must
obey the established financial -> authority -> registry lock order.
"""
from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from time import monotonic_ns

from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_registry import (
    _V3_PENDING_PREFIX, _digest, _path, _read, _revision, _store,
    _transition, _pinned_authority_clear, _publish_pinned_loss, _terminal_record,
)
from ._financial_preflight import _financial_state_commitment_locked
from ._independent_veto_prepare import _identity, _open
from ._receipt_transition_v2 import _validate, _MAX_HISTORY
from ._segment_receipt_persistence_v3 import (
    _encode, _require_segment_catalog, _V3ObservedLoss,
)

_ERROR = "V3_OBSERVATION_OWNER_UNVERIFIED"


def _require_prior_terminals(db, prior_terminals):
    """Compare the complete original terminal prefix under the registry lock."""
    for witness in prior_terminals:
        if _terminal_record(db, witness[0]) != witness:
            raise ValueError(_ERROR)


def _v3_request(
        original_row, expected_catalog, candidate, predecessor_pins,
        successor_pins, expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        reconciled, marks_verified, prior_terminals):
    """Reconstruct the original token from independently trusted evidence.

    Historical deadlines bind the original request, not fresh authorization.
    """
    _revision(deadline_ns)
    _revision(expected_checkpoint_revision)
    _digest(expected_policy_receipt)
    _digest(mark_receipt)
    _digest(expected)
    _require_segment_catalog(expected_catalog)
    _validate(candidate)
    if (type(original_row) is not tuple or len(original_row) != 14
            or type(original_row[0]) is not int or original_row[0] != 1
            or original_row[5] is not None or original_row[11:] != (None, None, 0)
            or type(original_row[9]) is not int
            or not 0 <= original_row[9] < _MAX_HISTORY
            or expected == _digest(original_row[10])
            or candidate.kind != "observe-mark"
            or candidate.successor != original_row[9] + 1
            or candidate.scope[:3] != (original_row[1], original_row[2], original_row[4])
            or type(equity) is not Decimal or not equity.is_finite()
            or type(reconciled) is not bool or type(marks_verified) is not bool
            or type(predecessor_pins) is not dict or type(successor_pins) is not dict):
        raise ValueError(_ERROR)
    predecessor_pins, successor_pins = dict(predecessor_pins), dict(successor_pins)
    revision = original_row[9]
    if (predecessor_pins.get("pinned_revision") != revision
            or successor_pins.get("pinned_revision") != revision + 1
            or type(prior_terminals) is not tuple or len(prior_terminals) != revision):
        raise ValueError(_ERROR)
    previous = None
    for number, witness in enumerate(prior_terminals, 1):
        if (type(witness) is not tuple or len(witness) != 4
                or type(witness[0]) is not int or witness[0] != number
                or type(witness[1]) is not str
                or not witness[1].startswith(_V3_PENDING_PREFIX)
                or _digest(witness[2]) == _digest(witness[3])
                or (previous is not None and witness[2] != previous)):
            raise ValueError(_ERROR)
        _digest(witness[1][len(_V3_PENDING_PREFIX):])
        previous = witness[3]
    if prior_terminals and previous != original_row[10]:
        raise ValueError(_ERROR)
    identity = tuple(map(_identity, candidate.scope[:3]))
    store = _path(original_row[6])
    # The request hash binds evidence, not the identity of its supplier.
    # A fresh caller must authenticate every input outside these stores.
    payload = ("alphora-v3-first-observation-pending-v1", original_row,
               expected_catalog, _encode(candidate), predecessor_pins,
               successor_pins, expected, str(equity), mark_receipt,
               expected_checkpoint_revision, expected_policy_receipt,
               deadline_ns, reconciled, marks_verified)
    if revision:
        payload = ("alphora-v3-next-observation-pending-v1", payload, prior_terminals)
    operation = _V3_PENDING_PREFIX + hashlib.sha256(json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        allow_nan=False).encode("ascii")).hexdigest()

    return operation, identity, store


def _commit_first_pinned_v3_observation(registry, **inputs):
    if inputs["original_row"][9] != 0:
        raise ValueError(_ERROR)
    return _commit_next_pinned_v3_observation(registry, prior_terminals=(), **inputs)


def _commit_next_pinned_v3_observation(
        registry, *, prior_terminals, original_row, expected_catalog, candidate,
        predecessor_pins, successor_pins, expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        reconciled, marks_verified):
    """Prearm, stage and consume exactly once; never clear the quarantine."""
    # Import here so the actual stage remains independently fault-injectable.
    from ._segment_receipt_persistence_v3 import _stage_v3_positive_observation_locked

    def fresh():
        if type(deadline_ns) is not int or monotonic_ns() >= deadline_ns:
            raise ValueError(_ERROR)

    fresh()
    operation, identity, store = _v3_request(
        original_row, expected_catalog, candidate, predecessor_pins,
        successor_pins, expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        reconciled, marks_verified, prior_terminals)
    predecessor_pins, successor_pins = dict(predecessor_pins), dict(successor_pins)
    enrollment = original_row[:5] + original_row[6:9]
    registry = Path(registry).absolute()
    revision = original_row[9]
    pending = original_row[:11] + (operation, None, 0)
    consumed = pending[:12] + (expected, 1)

    def prepare(row):
        fresh()
        if row != original_row:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET operation=? WHERE id=1 "
                "AND revision=? AND commitment=? AND veto IS NULL "
                "AND operation IS NULL AND expected IS NULL AND commit_started=0",
                (operation, revision, original_row[10]), pending)

    def consume(row):
        fresh()
        if row != pending:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET expected=?,commit_started=1 "
                "WHERE id=1 AND operation=? AND expected IS NULL "
                "AND commit_started=0 AND veto IS NULL",
                (expected, operation), consumed)

    # Publish and cold-confirm the exact PENDING before opening the
    # financial store or evaluating the checkpoint observation.
    with _pinned_authority_clear(registry, enrollment):
        with closing(_open(registry)) as check:
            check.execute("BEGIN IMMEDIATE")
            if _read(check, identity, require_terminal=True) != original_row:
                raise ValueError(_ERROR)
            _require_prior_terminals(check, prior_terminals)
        if _transition(registry, identity, prepare, require_terminal=True) != pending:
            raise ValueError(_ERROR)
    try:
        with _open_enrolled_financial_connection(
                str(store), device=original_row[7], inode=original_row[8]) as db:
            db.execute("BEGIN IMMEDIATE")
            with _pinned_authority_clear(registry, enrollment):
                with closing(_open(registry)) as check:
                    check.execute("BEGIN IMMEDIATE")
                    if _read(check, identity, require_terminal=True) != pending:
                        raise ValueError(_ERROR)
                    _store(registry, pending, store)
                    _require_prior_terminals(check, prior_terminals)
                fresh()
                _stage_v3_positive_observation_locked(
                    db, expected_catalog, candidate=candidate,
                    predecessor_pins=predecessor_pins, successor_pins=successor_pins,
                    pinned_full_prior=original_row[10], pinned_full_expected=expected,
                    equity=equity, mark_receipt=mark_receipt,
                    expected_checkpoint_revision=expected_checkpoint_revision,
                    expected_policy_receipt=expected_policy_receipt,
                    reconciled=reconciled, marks_verified=marks_verified)
                fresh()
                # Consume before financial COMMIT. Never retry this token
                # after a failed or ambiguous financial acknowledgement.
                if _transition(registry, identity, consume, store,
                               require_terminal=True) != consumed:
                    raise ValueError(_ERROR)
                with closing(_open(registry)) as check:
                    check.execute("BEGIN IMMEDIATE")
                    if _read(check, identity, require_terminal=True) != consumed:
                        raise ValueError(_ERROR)
                    _store(registry, consumed, store)
                    _require_prior_terminals(check, prior_terminals)
                    if (_financial_state_commitment_locked(db, expected_catalog)
                            != expected):
                        raise ValueError(_ERROR)
                    fresh()
                    db.commit()
                    if (db.in_transaction
                            or _read(check, identity, require_terminal=True) != consumed):
                        raise ValueError(_ERROR)
    except _V3ObservedLoss:
        # All financial/authority locks have unwound. If publication
        # fails or the process dies here, the PENDING row already exists.
        loss_token = "v3-loss-" + hashlib.sha256(operation.encode("ascii")).hexdigest()
        _publish_pinned_loss(registry, expected_row=pending, token=loss_token,
                             require_terminal=True)
        raise
    return consumed


def _finalize_first_pinned_v3_observation(registry, **inputs):
    """Publish a terminal witness exactly once; not runtime authorization."""
    if inputs["original_row"][9] != 0:
        raise ValueError(_ERROR)
    return _finalize_next_pinned_v3_observation(registry, prior_terminals=(), **inputs)


def _finalize_next_pinned_v3_observation(registry, **inputs):
    return _resolve_v3_observation(registry, confirm_only=False, **inputs)


def _confirm_first_pinned_v3_observation(registry, **inputs):
    """Read-only confirmation of an exact durable terminal after lost ACK.

    Never finishes a pending operation, replays financial DML, clears LOSS,
    or confers admission authority. Independently authenticated original
    request and both pin sets remain mandatory.
    """
    if inputs["original_row"][9] != 0:
        raise ValueError(_ERROR)
    return _confirm_next_pinned_v3_observation(registry, prior_terminals=(), **inputs)


def _confirm_next_pinned_v3_observation(registry, **inputs):
    """Confirm only the exact current terminal, never an older successor."""
    return _resolve_v3_observation(registry, confirm_only=True, **inputs)


def _resolve_v3_observation(
        registry, *, confirm_only, prior_terminals, original_row, expected_catalog, candidate,
        predecessor_pins, successor_pins, expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        reconciled, marks_verified):
    """Resolve only an exact already-committed first positive observation.

    Original enrollment, request and both pin sets must be independently
    authenticated by the caller. Never replay financial DML or treat a
    historical monotonic deadline as fresh permission. A predecessor,
    unconsumed attempt, independent LOSS, third state or mismatched evidence
    remains quarantined. Terminal evidence is not execution authority.
    """
    from ._financial_operation_finalization import _record_terminal
    from ._financial_operation_registry import _terminal_record
    from ._financial_preflight import _financial_state_evidence_locked
    from ._segment_receipt_persistence_v3 import _segment_history_locked
    from .session_equity import SessionEquityCheckpoint

    operation, identity, store = _v3_request(
        original_row, expected_catalog, candidate, predecessor_pins,
        successor_pins, expected, equity, mark_receipt,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        reconciled, marks_verified, prior_terminals)
    if reconciled is not True or marks_verified is not True:
        raise ValueError(_ERROR)
    registry = Path(registry).absolute()
    if registry.resolve(strict=True) != registry:
        raise ValueError(_ERROR)
    enrollment = original_row[:5] + original_row[6:9]
    consumed = original_row[:11] + (operation, expected, 1)
    revision = original_row[9]
    finalized = original_row[:9] + (revision + 1, expected, None, None, 0)
    terminal = (revision + 1, operation, original_row[10], expected)
    # No preliminary registry lock may be retained when acquiring financial.
    with _open_enrolled_financial_connection(
            str(store), device=original_row[7], inode=original_row[8]) as financial:
        financial.execute("BEGIN IMMEDIATE")
        if _financial_state_commitment_locked(financial, expected_catalog) != expected:
            raise ValueError(_ERROR)
        history = _segment_history_locked(financial, expected_catalog, pins=successor_pins)
        from ._receipt_transition_v2 import _ReceiptV2
        from ._session_segment_history import _verify_segment_history
        if (len(history) != revision + 1 or history[-1] != candidate
                or any(type(row) is not _ReceiptV2 or row.kind != "observe-mark"
                       for row in history)):
            raise ValueError(_ERROR)
        _verify_segment_history(history[:-1], **predecessor_pins)
        actual = tuple(_financial_state_evidence_locked(
            financial, expected_catalog, domain=domain)[0]
            for domain in ("receipt-content-v3", "receipt-economics-v3"))
        state = SessionEquityCheckpoint(financial)._snapshot_in_transaction()
        if (actual != (candidate.expected, candidate.economic_expected)
                or state.revision != expected_checkpoint_revision + 1
                or state.session_id != candidate.scope[3]
                or state.policy_receipt != expected_policy_receipt
                or state.last_mark_receipt != mark_receipt
                or state.last_equity != equity
                or state.halted or state.permanent_veto_reason is not None
                or financial.execute("PRAGMA main.foreign_key_check").fetchall()
                or financial.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
            raise ValueError(_ERROR)
        with _pinned_authority_clear(registry, enrollment):
            with closing(_open(registry)) as db:
                db.execute("BEGIN IMMEDIATE")
                old = _read(db, identity, require_terminal=True)
                _store(registry, old, store)
                _require_prior_terminals(db, prior_terminals)
                if confirm_only:
                    if (old != finalized or _terminal_record(db, revision + 1) != terminal
                            or db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
                        raise ValueError(_ERROR)
                    return old
                if old != consumed:
                    raise ValueError(_ERROR)
                before = db.total_changes
                cursor = db.execute(
                    "UPDATE main.veto_registry_v3 SET revision=?, commitment=?, "
                    "operation=NULL, expected=NULL, commit_started=0 WHERE id=1 "
                    "AND revision=? AND commitment=? AND operation=? "
                    "AND expected=? AND commit_started=1 AND veto IS NULL",
                    (revision + 1, expected, revision, original_row[10], operation, expected))
                _record_terminal(db, terminal)
                if (cursor.rowcount != 1 or db.total_changes - before != 2
                        or _read(db, identity, require_terminal=True) != finalized):
                    raise ValueError(_ERROR)
                _store(registry, finalized, store)
                db.commit()
            with closing(_open(registry)) as cold:
                cold.execute("BEGIN IMMEDIATE")
                observed = _read(cold, identity, require_terminal=True)
                _store(registry, observed, store)
                _require_prior_terminals(cold, prior_terminals)
                if (observed != finalized or _terminal_record(cold, revision + 1) != terminal
                        or cold.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
                    raise ValueError(_ERROR)
                return observed
