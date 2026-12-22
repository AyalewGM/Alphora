"""Restricted settlement-only request evidence, NOT runtime authority.

The future common owner supplies independently authenticated pins and a
chronological financial-effect history. This helper only validates and hashes
that evidence. It performs no DML, admission, dispatch, settlement or recovery.
No migration or inference from legacy fill-only cursors is supported.
"""
import hashlib
import json

from ._financial_operation_registry import _advanceable_revision, _digest
from ._independent_veto_prepare import _identity

_ERROR = "SETTLEMENT_REQUEST_UNVERIFIED"
_MAX_EFFECTS = 4096
_TERMINAL = ("CANCELLED_RELEASE", "EXPIRED_RELEASE")


def _hash(domain, value):
    return hashlib.sha256(
        domain + json.dumps(value, ensure_ascii=True,
                            separators=(",", ":")).encode("ascii")
    ).hexdigest()


def _history(rows):
    """Validate an exact, bounded global financial-effect sequence.

    A row is (sequence, event_id, order_id, attempt_id, kind, fill_id,
    effect_digest). The independently witnessed effect digest must cover the
    full immutable financial payload (including fees or release terms).
    A release is an effect even when it contains no new fill.
    """
    if type(rows) is not tuple or len(rows) > _MAX_EFFECTS:
        raise ValueError(_ERROR)
    events, fills, terminal, attempts = set(), set(), set(), {}
    attempt_owners = {}
    for i, row in enumerate(rows, 1):
        if type(row) is not tuple or len(row) != 7:
            raise ValueError(_ERROR)
        seq, event, order, attempt, kind, fill, digest = row
        if type(seq) is not int or seq != i or type(kind) is not str:
            raise ValueError(_ERROR)
        for token in (event, order, attempt):
            _identity(token)
        _digest(digest)
        if (event in events or order in terminal
                or attempts.setdefault(order, attempt) != attempt
                or attempt_owners.setdefault(attempt, order) != order):
            raise ValueError(_ERROR)
        events.add(event)
        if kind == "FILL":
            _identity(fill)
            if fill in fills:
                raise ValueError(_ERROR)
            fills.add(fill)
        elif kind in _TERMINAL:
            if fill is not None:
                raise ValueError(_ERROR)
            terminal.add(order)
        else:
            raise ValueError(_ERROR)
    return rows


def _effect_prefix_digest(rows):
    return _hash(b"alphora-settlement-effect-prefix-v1\0", _history(rows))


def _settlement_request_digest(*, portfolio, authority, epoch, revision,
                               prior, loss, operation, session, policy,
                               order, attempt, posted, accepted,
                               trusted_prefix_digest):
    """Bind one terminal recovery suffix to an independently pinned prefix.

    Scope is intentionally limited to a single order/attempt whose missing
    effects end in a cancellation or expiration release. Interleaved missing
    effects belonging to other orders require a separately reviewed operation.
    A matching digest is not a grant; callers must independently authenticate
    both digests, payloads, enrollment, current LOSS and prior commitment.
    """
    for token in (portfolio, authority, epoch, loss, operation, session,
                  policy, order, attempt):
        _identity(token)
    if portfolio == authority:
        raise ValueError(_ERROR)
    _advanceable_revision(revision)
    _digest(prior)
    _digest(trusted_prefix_digest)
    posted, accepted = _history(posted), _history(accepted)
    if (len(accepted) <= len(posted)
            or accepted[:len(posted)] != posted
            or _effect_prefix_digest(posted) != trusted_prefix_digest):
        raise ValueError(_ERROR)
    suffix = accepted[len(posted):]
    if (suffix[-1][4] not in _TERMINAL
            or any(row[2:4] != (order, attempt) for row in suffix)
            or any(row[4] != "FILL" for row in suffix[:-1])):
        raise ValueError(_ERROR)
    return _hash(b"alphora-settlement-only-request-v1\0", (
        portfolio, authority, epoch, revision, prior, loss, operation,
        session, policy, order, attempt, len(posted), trusted_prefix_digest,
        suffix,
    ))


def _verify_settlement_request(*, trusted_request_digest, **evidence):
    """Check a separately supplied digest, never mint an authorization."""
    if _settlement_request_digest(**evidence) != _digest(trusted_request_digest):
        raise ValueError(_ERROR)
