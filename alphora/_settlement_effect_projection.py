"""Proposed canonical source/effect linkage, NOT an authenticated journal.

The common financial owner must independently authenticate the complete source
history and its immutable economic payloads. This pure projection does not read
or migrate the legacy lifecycle/cursor, grant authority, or post any effects.
"""
from ._financial_operation_registry import _digest
from ._independent_veto_prepare import _identity
from ._settlement_request_evidence import _hash, _history, _MAX_EFFECTS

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
            if fill is not None or order in seen_orders:
                raise ValueError(_ERROR)
            seen_orders.add(order)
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
