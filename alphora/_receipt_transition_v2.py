"""Proposed V2 typed receipt classifier for #42, with no persistence or authority.

The existing V1 schema, digest, owners and runtime remain unchanged. Inputs are
structural evidence, not authenticated pins. A fresh candidate is NOT permission
to prearm, execute, settle, clear a halt, or retry after an interrupted commit.
Only an independently authenticated, serialized owner can make those decisions.
This contract deliberately supports a single scope/session/policy and full
settlements only. It is not a migration or a SQLite capacity calculation.
"""
from dataclasses import dataclass, astuple, replace
import hashlib
import json
import re

_MAX_REVISION = 2**63 - 1
_MAX_HISTORY = 100_000
_OWNERS = {
    "admit-buy": "buy-admission",
    "settle-buy": "buy-settlement",
    "admit-sell": "sell-admission",
    "settle-sell": "sell-settlement",
    "observe-mark": "checkpoint-observer",
}


def _reject():
    raise ValueError("V2_RECEIPT_EVIDENCE_UNVERIFIED")


def _identifier(value):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        _reject()


def _digest(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
        _reject()


def _revision(value):
    if type(value) is not int or not 0 <= value <= _MAX_REVISION:
        _reject()


@dataclass(frozen=True)
class _ReceiptV2:
    # Scope: portfolio, authority, epoch, exchange session.
    scope: tuple
    session_revision: int
    policy_revision: int
    successor: int
    kind: str
    instance: str
    request_digest: str
    prior: str
    expected: str
    economic_prior: str
    economic_expected: str
    order: str | None = None
    admission: str | None = None


def _request_digest_v2(row):
    """Canonical structural commitment, NOT an authentication mechanism.

    Bind operation instance, scope, revisions, order/admission link and both
    state commitments. Exclude only the digest itself. The serialized owner
    must independently authenticate the underlying request and evidence.
    Anyone can calculate this digest.
    """
    fields = astuple(row)
    payload = ("alphora-receipt-v2-request", fields[:6], fields[7:])
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"),
        allow_nan=False).encode("ascii")).hexdigest()


def _validate(row):
    if type(row) is not _ReceiptV2 or type(row.scope) is not tuple or len(row.scope) != 4:
        _reject()
    for value in (*row.scope, row.instance):
        _identifier(value)
    if row.scope[0] == row.scope[1]:
        _reject()
    for value in (row.session_revision, row.policy_revision, row.successor):
        _revision(value)
    for value in (row.request_digest, row.prior, row.expected,
                  row.economic_prior, row.economic_expected):
        _digest(value)
    if type(row.kind) is not str or row.kind not in _OWNERS or row.successor == 0:
        _reject()
    if row.prior == row.expected:
        _reject()
    if row.kind == "observe-mark":
        if (row.order is not None or row.admission is not None
                or row.economic_prior != row.economic_expected):
            _reject()
    else:
        _identifier(row.order)
        if row.kind.startswith("admit-"):
            if row.admission is not None:
                _reject()
        else:
            _identifier(row.admission)
    if row.request_digest != _request_digest_v2(row):
        _reject()


def _wire_size(row):
    # Proposed canonical evidence framing only; SQL catalog/row growth and
    # every other owner effect still need an independently reviewed budget.
    _validate(row)
    return 8 + len(json.dumps(("receipt-v2", astuple(row)), ensure_ascii=True,
                              separators=(",", ":"), allow_nan=False).encode("ascii"))

 
def _settlement_wire_bound(admission):
    """Upper bound for one linked full-settlement receipt, not SQLite bytes."""
    bound = replace(
        admission, kind=admission.kind.replace("admit-", "settle-"),
        instance="X" * 128, successor=_MAX_REVISION,
        admission=admission.instance)
    return _wire_size(replace(bound, request_digest=_request_digest_v2(bound)))


def _classify_receipt_v2(history, candidate, *, owner, genesis, economic_genesis,
                         pinned_scope, pinned_session_revision, pinned_policy_revision,
                         pinned_revision, pinned_head, pinned_economic_head,
                         now, deadline, mark_headroom=None):
    """Return ("HISTORICAL_READ_ONLY", original) or ("FRESH_CANDIDATE", row).

    Replay compares the ENTIRE immutable receipt, including the original
    request digest and successor. No fresh mutation on replay. A distinct
    instance needs current CAS and an unexpired deadline. The caller must
    independently verify authority, time, all pins and canonical economics;
    the supplied fields cannot establish any of those properties.

    mark_headroom = (available_rows, available_wire_bytes, reserved_rows,
    reserved_wire_bytes) in the proposed wire domain. The caller must derive
    the bounds independently; all fresh transitions preserve outstanding
    full-settlement headroom. A settlement may consume only its linked
    reservation. An admission must have space for itself and its linked
    settlement. No actual reservation, capacity credit or DB write.
    """
    _validate(candidate)
    for value in (genesis, economic_genesis, pinned_head, pinned_economic_head):
        _digest(value)
    _revision(pinned_revision)
    _revision(pinned_session_revision)
    _revision(pinned_policy_revision)
    if (type(pinned_scope) is not tuple or pinned_scope != candidate.scope
            or pinned_session_revision != candidate.session_revision
            or pinned_policy_revision != candidate.policy_revision):
        _reject()
    if (type(history) is not tuple or len(history) > _MAX_HISTORY
            or pinned_revision != len(history)
            or type(owner) is not str or owner != _OWNERS[candidate.kind]):
        _reject()
    instances, admitted, settled = {}, {}, set()
    head, economic = genesis, economic_genesis
    scope = (candidate.scope, candidate.session_revision, candidate.policy_revision)

    def check_next(row, number):
        _validate(row)
        if ((row.scope, row.session_revision, row.policy_revision) != scope
                or row.successor != number or row.prior != head
                or row.economic_prior != economic or row.instance in instances):
            _reject()
        if row.kind.startswith("admit-"):
            if row.order in admitted:
                _reject()
            admitted[row.order] = row
        elif row.kind.startswith("settle-"):
            previous = admitted.get(row.order)
            if (previous is None or previous.instance != row.admission
                    or previous.kind != row.kind.replace("settle-", "admit-")
                    or row.order in settled):
                _reject()
            settled.add(row.order)
        instances[row.instance] = row

    for number, row in enumerate(history, 1):
        check_next(row, number)
        head, economic = row.expected, row.economic_expected
    if (head, economic) != (pinned_head, pinned_economic_head):
        _reject()
    old = instances.get(candidate.instance)
    if old is not None:
        if old != candidate:
            _reject()
        return "HISTORICAL_READ_ONLY", old
    if len(history) >= _MAX_HISTORY:
        _reject()
    if (type(now) is not int or type(deadline) is not int
            or not 0 <= now < deadline <= _MAX_REVISION):
        _reject()
    # Derive outstanding obligations from the validated immutable predecessor,
    # not from the caller's claimed reservation counts alone.
    pending = [row for order, row in admitted.items() if order not in settled]
    required_bytes = sum(_settlement_wire_bound(row) for row in pending)
    if (type(mark_headroom) is not tuple or len(mark_headroom) != 4
            or any(type(n) is not int or not 0 <= n <= _MAX_REVISION
                   for n in mark_headroom)):
        _reject()
    rows, wire_bytes, reserved_rows, reserved_bytes = mark_headroom
    if (reserved_rows < len(pending) or reserved_bytes < required_bytes
            or rows < reserved_rows or wire_bytes < reserved_bytes
            or _MAX_HISTORY - len(history) < reserved_rows):
        _reject()

    # Validate the operation/link before allocating its structural budget.
    check_next(candidate, pinned_revision + 1)
    extra_rows = 0
    extra_bytes = 0
    if candidate.kind.startswith("admit-"):
        extra_rows = 1
        extra_bytes = _settlement_wire_bound(candidate)
    elif candidate.kind.startswith("settle-"):
        extra_rows = -1
        extra_bytes = -_settlement_wire_bound(admitted[candidate.order])

    if (rows - reserved_rows < 1 + extra_rows
            or _MAX_HISTORY - len(history) - reserved_rows < 1 + extra_rows
            or wire_bytes - reserved_bytes < _wire_size(candidate) + extra_bytes):
        _reject()
    return "FRESH_CANDIDATE", candidate
