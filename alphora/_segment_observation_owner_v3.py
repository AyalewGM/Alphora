"""Restricted first-observation V3 owner fence; not runtime authorization.

The caller must independently authenticate the original enrollment, catalog,
full and segment pins, valuation evidence and same-invocation deadline.
No externally authenticated enrollment provider, terminal finalizer,
settlement, rollover, resumed PENDING or dispatch path is supplied here.
A consumed attempt is intentionally quarantined until separately verified
terminal reconciliation is implemented. All participating writers must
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
    _transition, _pinned_authority_clear, _publish_pinned_loss,
)
from ._financial_preflight import _financial_state_commitment_locked
from ._independent_veto_prepare import _identity, _open
from ._receipt_transition_v2 import _validate
from ._segment_receipt_persistence_v3 import (
    _encode, _require_segment_catalog, _V3ObservedLoss,
)

_ERROR = "V3_OBSERVATION_OWNER_UNVERIFIED"


def _commit_first_pinned_v3_observation(
        registry, *, original_row, expected_catalog, candidate,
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
            or type(original_row[9]) is not int or original_row[9] != 0
            or expected == _digest(original_row[10])
            or candidate.kind != "observe-mark" or candidate.successor != 1
            or candidate.scope[:3] != (original_row[1], original_row[2], original_row[4])
            or type(equity) is not Decimal or not equity.is_finite()
            or type(reconciled) is not bool or type(marks_verified) is not bool
            or type(predecessor_pins) is not dict or type(successor_pins) is not dict):
        raise ValueError(_ERROR)
    predecessor_pins, successor_pins = dict(predecessor_pins), dict(successor_pins)
    if (predecessor_pins.get("pinned_revision") != 0
            or successor_pins.get("pinned_revision") != 1):
        raise ValueError(_ERROR)
    identity = tuple(map(_identity, candidate.scope[:3]))
    store = _path(original_row[6])
    enrollment = original_row[:5] + original_row[6:9]
    registry = Path(registry).absolute()
    # The request hash binds evidence, not the identity of its supplier.
    # A fresh caller must authenticate every input outside these stores.
    payload = ("alphora-v3-first-observation-pending-v1", original_row,
               expected_catalog, _encode(candidate), predecessor_pins,
               successor_pins, expected, str(equity), mark_receipt,
               expected_checkpoint_revision, expected_policy_receipt,
               deadline_ns, reconciled, marks_verified)
    operation = _V3_PENDING_PREFIX + hashlib.sha256(json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        allow_nan=False).encode("ascii")).hexdigest()
    pending = original_row[:11] + (operation, None, 0)
    consumed = pending[:12] + (expected, 1)

    def prepare(row):
        fresh()
        if row != original_row:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET operation=? WHERE id=1 "
                "AND revision=0 AND commitment=? AND veto IS NULL "
                "AND operation IS NULL AND expected IS NULL AND commit_started=0",
                (operation, original_row[10]), pending)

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
