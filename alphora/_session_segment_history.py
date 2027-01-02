"""Structural V3 segment-chain contract for P0 #42, not operational authority.

Legacy V1/V2 readers and registry gates remain unchanged. A future common
owner must independently authenticate the pins, validate calendar, opening
marks, immutable ledger economics and the durable veto, then atomically
persist and finalize the boundary. No SQL, admission, migration or halt reset.
"""
from dataclasses import astuple, dataclass
from datetime import date
import hashlib
import json

from ._receipt_transition_v2 import (
    _ReceiptV2, _validate, _digest, _identifier, _revision, _MAX_HISTORY, _wire_size, _settlement_wire_bound,
)


@dataclass(frozen=True)
class _SessionBoundaryV3:
    successor: int
    instance: str
    previous_session: str
    next_session: str
    previous_session_revision: int
    next_session_revision: int
    policy_revision: int
    prior: str
    expected: str
    economic_prior: str
    economic_expected: str
    # Receipt-local boundary digest, not the outer registry request digest
    # that includes the full successor commitment (which includes this row).
    # Structural readers do not authenticate either digest.
    rollover_request: str
    opening_evidence: str
    origin_history_receipt: str


def _reject():
    raise ValueError("SESSION_SEGMENT_HISTORY_UNVERIFIED")


def _date(value):
    if type(value) is not str:
        _reject()
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        _reject()
    return parsed


def _frame(payload):
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    ).encode("ascii")).hexdigest()


def _verify_segment_history(
        history, *, genesis_scope, genesis_session_revision, policy_revision,
        genesis, economic_genesis, origin_history_receipt, pinned_revision,
        pinned_scope, pinned_session_revision, pinned_head, pinned_economic_head,
        pinned_chain):
    """Verify immutable history against externally retained pins.

    Global successor numbering includes boundaries; no historical V2 rows
    are renumbered. Policy activation is intentionally unsupported. Boundary
    economics may have a different storage digest due to session metadata;
    the authenticated writer must separately prove unchanged cash, quantities,
    fills and ledger genesis. Structural validation is not authentication.
    """
    if (type(history) is not tuple or len(history) > _MAX_HISTORY
            or type(genesis_scope) is not tuple or len(genesis_scope) != 4
            or type(pinned_scope) is not tuple or len(pinned_scope) != 4
            or genesis_scope[0] == genesis_scope[1]):
        _reject()
    for value in (*genesis_scope, *pinned_scope):
        _identifier(value)
    for value in (genesis_session_revision, policy_revision, pinned_revision,
                  pinned_session_revision):
        _revision(value)
    for value in (genesis, economic_genesis, origin_history_receipt,
                  pinned_head, pinned_economic_head, pinned_chain):
        _digest(value)
    if pinned_revision != len(history):
        _reject()
    _date(genesis_scope[3])
    scope, revision = genesis_scope, genesis_session_revision
    head, economics = genesis, economic_genesis
    chain = _frame(("alphora-segment-genesis-v3", scope, revision,
                    policy_revision, head, economics, origin_history_receipt))
    instances, orders, pending = set(), set(), {}
    for number, row in enumerate(history, 1):
        if type(row) is _ReceiptV2:
            _validate(row)
            if (row.scope != scope or row.session_revision != revision
                    or row.policy_revision != policy_revision):
                _reject()
            if row.kind.startswith("admit-"):
                if row.order in orders:
                    _reject()
                orders.add(row.order)
                pending[row.order] = row
            elif row.kind.startswith("settle-"):
                original = pending.get(row.order)
                if (original is None or original.instance != row.admission
                        or original.kind.replace("admit-", "settle-") != row.kind):
                    _reject()
                del pending[row.order]
            tag = "observation-or-order-v2"
        elif type(row) is _SessionBoundaryV3:
            _identifier(row.instance)
            for value in (row.successor, row.previous_session_revision,
                          row.next_session_revision, row.policy_revision):
                _revision(value)
            for value in (row.prior, row.expected, row.economic_prior,
                          row.economic_expected, row.rollover_request,
                          row.opening_evidence, row.origin_history_receipt):
                _digest(value)
            if (pending or _date(row.previous_session) != _date(scope[3])
                    or _date(row.next_session) <= _date(row.previous_session)
                    or row.previous_session_revision != revision
                    or row.next_session_revision != revision + 1
                    or row.policy_revision != policy_revision
                    or row.origin_history_receipt != origin_history_receipt
                    or row.expected == row.prior):
                _reject()
            scope = (*scope[:3], row.next_session)
            revision = row.next_session_revision
            tag = "boundary-v3"
        else:
            _reject()
        if (row.successor != number or row.instance in instances
                or row.prior != head or row.economic_prior != economics):
            _reject()
        instances.add(row.instance)
        head, economics = row.expected, row.economic_expected
        chain = _frame(("alphora-segment-chain-v3", chain, tag, astuple(row)))
    if ((scope, revision, head, economics, chain)
            != (pinned_scope, pinned_session_revision, pinned_head,
                pinned_economic_head, pinned_chain)):
        _reject()
    return scope, revision, head, economics, chain


def _verify_segment_append_capacity(
        history, candidate, *, available_rows, available_wire_bytes,
        emergency_rows, emergency_wire_bytes, **successor_pins):
    """Verify proposed append preserves settlement and safety headroom.

    Wire-domain bounds only, not SQL capacity. The protected writer must
    independently authenticate both history pins and derive real capacity
    under its serialized transaction. This grants no mutation authority.
    """
    if type(history) is not tuple or len(history) >= _MAX_HISTORY:
        _reject()
    for amount in (available_rows, available_wire_bytes,
                   emergency_rows, emergency_wire_bytes):
        _revision(amount)
    if not emergency_rows or not emergency_wire_bytes:
        _reject()
    successor = history + (candidate,)
    verified = _verify_segment_history(successor, **successor_pins)
    pending = {}
    for row in successor:
        if type(row) is _ReceiptV2:
            if row.kind.startswith("admit-"):
                pending[row.order] = row
            elif row.kind.startswith("settle-"):
                del pending[row.order]
    if type(candidate) is _SessionBoundaryV3:
        wire = 8 + len(json.dumps(
            ("session-boundary-v3", astuple(candidate)), ensure_ascii=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("ascii"))
    else:
        wire = _wire_size(candidate)
    required_rows = 1 + len(pending) + emergency_rows
    required_wire = (wire + sum(_settlement_wire_bound(row)
                               for row in pending.values())
                     + emergency_wire_bytes)
    if (available_rows < required_rows
            or _MAX_HISTORY - len(history) < required_rows
            or available_wire_bytes < required_wire):
        _reject()
    return verified
