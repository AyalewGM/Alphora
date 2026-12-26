"""Proposed canonical source/effect linkage, NOT an authenticated journal.

The common financial owner must independently authenticate the complete source
history and its immutable economic payloads. This pure projection does not read
or migrate the legacy lifecycle/cursor, grant authority, or post any effects.
"""
from ._financial_operation_registry import _advanceable_revision, _digest
from ._independent_veto_prepare import _identity
from ._settlement_request_evidence import (
    _effect_prefix_digest, _hash, _history, _MAX_EFFECTS,
)

_ERROR = "SETTLEMENT_SOURCE_UNVERIFIED"
_MAX_SOURCE = 2 * _MAX_EFFECTS
_RELEASE = ("CANCELLED_RELEASE", "EXPIRED_RELEASE")


def _project_source(*, scope, source):
    """Proposed rows: (source_seq, event, order, attempt, kind, fill, payload).

    scope is (portfolio, authority, epoch, session, policy). Each payload is
    a digest of the full independently witnessed immutable source economics.
    ACCEPTED is not a financial effect. Its original sequence and payload
    remain in the chained digest; dense effect numbering is not a replacement
    for source provenance. FILLED is terminal, PARTIAL_FILL is not.
    """
    if (type(scope) is not tuple or len(scope) != 5
            or type(source) is not tuple or len(source) > _MAX_SOURCE):
        raise ValueError(_ERROR)
    for token in scope:
        _identity(token)
    if scope[0] == scope[1]:
        raise ValueError(_ERROR)
    chain = _hash(b"alphora-settlement-source-genesis-v1\0", scope)
    events, fills, open_orders, seen_orders = set(), set(), {}, set()
    seen_attempts = set()
    effects = []
    for index, row in enumerate(source, 1):
        if type(row) is not tuple or len(row) != 7:
            raise ValueError(_ERROR)
        seq, event, order, attempt, kind, fill, payload = row
        if type(seq) is not int or seq != index or type(kind) is not str:
            raise ValueError(_ERROR)
        for token in (event, order, attempt):
            _identity(token)
        _digest(payload)
        if event in events:
            raise ValueError(_ERROR)
        events.add(event)
        chain = _hash(b"alphora-settlement-source-link-v1\0", (chain, row))
        if kind == "ACCEPTED":
            if (fill is not None or order in seen_orders
                    or attempt in seen_attempts):
                raise ValueError(_ERROR)
            seen_orders.add(order)
            seen_attempts.add(attempt)
            open_orders[order] = attempt
            continue
        if open_orders.get(order) != attempt:
            raise ValueError(_ERROR)
        if kind in ("PARTIAL_FILL", "FILLED"):
            _identity(fill)
            if fill in fills:
                raise ValueError(_ERROR)
            fills.add(fill)
            effect_kind = "FILL"
        elif kind in _RELEASE and fill is None:
            effect_kind = kind
        else:
            raise ValueError(_ERROR)
        if kind != "PARTIAL_FILL":
            del open_orders[order]
        # Commit the entire original source prefix, not just the dense number.
        # A later ACCEPTED-only event cannot change an earlier effect digest.
        effects.append((len(effects) + 1, event, order, attempt, effect_kind,
                        fill, _hash(b"alphora-settlement-source-effect-v1\0",
                                    (chain, seq))))
        if len(effects) > _MAX_EFFECTS:
            raise ValueError(_ERROR)
    return chain, _history(tuple(effects))


def _verify_effect_projection(*, scope, source, trusted_source_digest):
    """Return exact projected effects only against a separately supplied pin.

    The future owner must pin this full source digest as well as the request
    digest in the same independently authorized operation. Recomputing the pin
    from local rows alone is not authentication. Both bounds are prototype
    limits; admission must reserve recoverable capacity before runtime use.
    """
    actual, effects = _project_source(scope=scope, source=source)
    if actual != _digest(trusted_source_digest):
        raise ValueError(_ERROR)
    return effects


def _contiguous_recovery_digest(*, scope, revision, prior, loss, operation,
                                source, trusted_source_digest, posted,
                                trusted_prefix_digest, end):
    """Bind a bounded, possibly multi-order contiguous recovery interval.

    Unlike v1 terminal-only evidence, an interval may end in a fill and may
    include effects from several orders. The complete source pin includes
    trailing nonfinancial events. Only the owner may authenticate the pins,
    map source economics, stage the exact successor and atomically consume
    this distinct operation type under sticky LOSS. No authorization or DML
    is provided here. The successor is staged separately (the operation
    receipt itself may be part of its commitment).
    """
    for token in (loss, operation):
        _identity(token)
    _advanceable_revision(revision)
    _digest(prior)
    _digest(trusted_prefix_digest)
    effects = _verify_effect_projection(
        scope=scope, source=source, trusted_source_digest=trusted_source_digest)
    posted = _history(posted)
    start = len(posted)
    if (type(end) is not int or not start < end <= len(effects)
            or effects[:start] != posted
            or _effect_prefix_digest(posted) != trusted_prefix_digest):
        raise ValueError(_ERROR)
    return _hash(b"alphora-contiguous-settlement-recovery-v2\0", (
        scope, revision, prior, loss, operation, trusted_source_digest,
        len(source), len(effects), start, trusted_prefix_digest, end,
        effects[start:end],
    ))


def _verify_contiguous_recovery(*, trusted_request_digest, **evidence):
    """Compare an independently supplied v2 request pin; never grant access."""
    if _contiguous_recovery_digest(**evidence) != _digest(trusted_request_digest):
        raise ValueError(_ERROR)

def _quantity_capacity_evidence(*, scope, revision, prior, source,
                                trusted_source_digest, quantities, prospective):
    """Derive worst-case future source/effect slots from integer obligations.

    quantities is one independently witnessed positive share quantity per
    source row: accepted total, actual fill quantity, or terminal unfilled
    quantity. prospective is the complete sorted tuple of not-yet-accepted
    (order, attempt, shares) obligations, INCLUDING the proposed admission
    and any ambiguous in-flight attempts. The protected owner must obtain
    these facts from independent evidence, not caller estimates.

    Each remaining share can generate at most one positive integer fill.
    Cancellation/expiry consumes ALL residual shares in one terminal event,
    so it cannot require more slots than the remaining share count. A new
    prospective order also requires its ACCEPTED source event. No capacity
    is credited for a planned cancellation or unverified venue absence.

    The witness binds the exact source pin and financial predecessor. This
    is a count prerequisite only, not a durable reservation, authentication,
    row/byte envelope, permission to dispatch, or settlement execution.
    """
    from ._exact_valuation import MAX_SHARES

    _advanceable_revision(revision)
    _digest(prior)
    effects = _verify_effect_projection(
        scope=scope, source=source, trusted_source_digest=trusted_source_digest)
    if (type(quantities) is not tuple or len(quantities) != len(source)
            or type(prospective) is not tuple or len(prospective) > _MAX_SOURCE):
        raise ValueError(_ERROR)
    def shares(n):
        if type(n) is not int or not 0 < n <= MAX_SHARES:
            raise ValueError(_ERROR)
        return n

    remaining, seen, attempts = {}, set(), set()
    for row, n in zip(source, quantities):
        _, _, order, attempt, kind, _, _ = row
        n = shares(n)
        if kind == "ACCEPTED":
            remaining[order] = n
            seen.add(order)
            attempts.add(attempt)
            continue
        left = remaining[order] - n
        if (left < 0 or (kind == "PARTIAL_FILL" and left == 0)
                or (kind != "PARTIAL_FILL" and left != 0)):
            raise ValueError(_ERROR)
        if left:
            remaining[order] = left
        else:
            del remaining[order]

    proposed_shares = 0
    previous_order = None
    for row in prospective:
        if type(row) is not tuple or len(row) != 3:
            raise ValueError(_ERROR)
        order, attempt, qty = row
        _identity(order)
        _identity(attempt)
        if (order in seen or attempt in attempts
                or (previous_order is not None and order <= previous_order)):
            raise ValueError(_ERROR)
        seen.add(order)
        attempts.add(attempt)
        previous_order = order
        proposed_shares += shares(qty)
    future_effects = sum(remaining.values()) + proposed_shares
    future_source = future_effects + len(prospective)
    if (len(source) + future_source > _MAX_SOURCE
            or len(effects) + future_effects > _MAX_EFFECTS):
        raise ValueError("SETTLEMENT_RECOVERY_CAPACITY_EXCEEDED")
    witness = _hash(b"alphora-settlement-quantity-capacity-v1\0", (
        scope, revision, prior, trusted_source_digest, quantities, prospective,
        future_source, future_effects,
    ))
    return witness, (future_source, future_effects)


def _verify_quantity_capacity(*, trusted_capacity_digest, **evidence):
    """Check independently supplied quantity witness; return count envelope."""
    witness, envelope = _quantity_capacity_evidence(**evidence)
    if witness != _digest(trusted_capacity_digest):
        raise ValueError(_ERROR)
    return envelope
