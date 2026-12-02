"""Read-only full-state replay witness for bounded synthetic fixtures.

Not a checkpoint decoder, durable storage format, authentication mechanism,
or authorization to restore state or release reservations. Compare only
against independently rebuilt fixture state. No runtime call sites.
"""
from dataclasses import asdict
from datetime import timezone

from .bounded_local_replay import _encode
from .paper import PaperBrokerAdapter


def replay_state_witness(venue: PaperBrokerAdapter) -> str:
    """Capture exact venue state, including non-public accounting and IDs.

    Caller must own a detached, quiescent venue rebuilt from bounded replay.
    Full historical state is deliberately retained here; this is not a
    compacted or segmented store. The witness is schema-specific and must
    change with the simulator's internal state contract.
    """
    if type(venue) is not PaperBrokerAdapter:
        raise ValueError("INVALID_REPLAY_WITNESS_VENUE")

    def utc(at):
        return None if at is None else at.astimezone(timezone.utc).isoformat()

    return _encode({
        "schema": "alphora-replay-state-witness-v1",
        "cash": venue._cash,
        "session_open_equity": venue._session_open_equity,
        "reserved_cash": venue._reserved,
        "fee": venue._fee,
        "slippage_bps": venue._slippage_bps,
        "positions_exact": venue._positions,
        "reserved_shares": venue._reserved_shares,
        "orders": {key: asdict(order) for key, order in venue._orders.items()},
        "by_client": venue._by_client,
        "refused": {key: [terms, asdict(ack)]
                    for key, (terms, ack) in venue._refused.items()},
        "sequence": venue._sequence,
        "next_order_number": len(venue._sequence) + 1,
        "marks": venue._marks,
        "mark_times": {key: utc(at) for key, at in venue._mark_times.items()},
        "latest_advance_at": utc(venue._latest_advance_at),
        "fills": {key: [asdict(event) for event in events]
                  for key, events in venue._events.items()},
    })
