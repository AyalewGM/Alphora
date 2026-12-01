"""Offline segment capacity planning; never grants OMS or rollover authority.

Reference scope: whole-share, full-fill-or-cancel local simulator. Count one
terminal event per working order and one dispatch plus one fill attempt per
potentially held symbol. This is a conservative plan for resolving the current
book then attempting liquidation, not a guarantee of fills, fees, disk space,
partial-fill support, or unlimited retries. Apply only to projected discretionary
post-state, never as a veto on a protective exit/cancellation. Actual admission
must be atomic with authenticated state and a safe segment transition.
"""
from dataclasses import dataclass
import re

from .bounded_local_replay import MAX_EVENTS

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")


@dataclass(frozen=True)
class SegmentCapacityPlan:
    retained_events: int
    event_capacity: int
    terminal_slots: int
    liquidation_slots: int

    @property
    def required_future_slots(self):
        return self.terminal_slots + self.liquidation_slots

    @property
    def uncommitted_slots(self):
        return self.event_capacity - self.retained_events - self.required_future_slots

    @property
    def projected_discretionary_state_fits(self):
        return self.uncommitted_slots >= 0


def plan_segment_capacity(*, retained_events, event_capacity, held_symbols,
                          working_orders):
    """Calculate slot budget from an explicitly supplied projected book.

    held_symbols: unique symbols of nonzero long positions (tuple).
    working_orders: tuple of (side, symbol), one pair per working order;
    duplicates represent distinct obligations. A working BUY may add a
    holding even if no holding exists yet. A working SELL cannot establish
    a new long holding. Counts are not authenticated financial evidence.
    """
    if (type(event_capacity) is not int or not 1 <= event_capacity <= MAX_EVENTS
            or type(retained_events) is not int
            or not 0 <= retained_events <= event_capacity):
        raise ValueError("INVALID_SEGMENT_CAPACITY")
    if (type(held_symbols) is not tuple or len(held_symbols) > MAX_EVENTS
            or type(working_orders) is not tuple or len(working_orders) > MAX_EVENTS):
        raise ValueError("INVALID_SEGMENT_BOOK")
    if any(type(s) is not str or not _SYMBOL.fullmatch(s) for s in held_symbols):
        raise ValueError("INVALID_SEGMENT_BOOK")
    held = set(held_symbols)
    if len(held) != len(held_symbols):
        raise ValueError("INVALID_SEGMENT_BOOK")
    possible = set(held)
    for order in working_orders:
        if type(order) is not tuple or len(order) != 2:
            raise ValueError("INVALID_SEGMENT_BOOK")
        side, symbol = order
        if (type(side) is not str or side not in ("BUY", "SELL")
                or type(symbol) is not str or not _SYMBOL.fullmatch(symbol)):
            raise ValueError("INVALID_SEGMENT_BOOK")
        if side == "BUY":
            possible.add(symbol)
        elif symbol not in held:
            raise ValueError("INVALID_SEGMENT_BOOK")
    return SegmentCapacityPlan(retained_events, event_capacity,
                               len(working_orders), 2 * len(possible))
