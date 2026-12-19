"""Inert P0 #42 calendar preflight; never authorizes session rollover.

The independent calendar owner must supply the expected venue and digest.
This checks consistency of offline content only: no authenticated clock,
calendar source, mark or settlement evidence is established here.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
import re

from .research.session_calendar import CalendarReceipt, inspect_session_calendar


@dataclass(frozen=True)
class RolloverCalendarWindow:
    previous_session: str
    next_session: str
    previous_close_utc: datetime
    next_open_utc: datetime
    calendar_sha256: str
    venue_mic: str


def _instant(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("INVALID_ROLLOVER_TIME")
    return value.astimezone(timezone.utc)


def _day(value):
    if type(value) is not str or len(value) != 10:
        raise ValueError("INVALID_ROLLOVER_SESSION")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("INVALID_ROLLOVER_SESSION")
    return parsed


def verify_rollover_calendar(
    calendar: CalendarReceipt, *, expected_calendar_sha256: str,
    expected_venue_mic: str, previous_session: str, next_session: str,
    final_mark_at: datetime, rollover_at: datetime,
) -> RolloverCalendarWindow:
    """Require adjacent sessions and a completed prior close before next open.

    A conservative first integration excludes halted venues and late or
    early rollovers. It will require independent final-mark, no-pending,
    durable ledger/venue and effective-policy evidence in addition to
    this window. Do not turn a returned window into an authorization flag.
    """
    if (type(calendar) is not CalendarReceipt
            or type(expected_calendar_sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", expected_calendar_sha256) is None
            or type(expected_venue_mic) is not str
            or re.fullmatch(r"[A-Z]{4}", expected_venue_mic) is None
            or calendar.sha256 != expected_calendar_sha256
            or calendar.venue_mic != expected_venue_mic):
        raise ValueError("ROLLOVER_CALENDAR_PIN_MISMATCH")
    try:
        verified = inspect_session_calendar(
            calendar.days, venue_mic=calendar.venue_mic,
            start=calendar.start, end=calendar.end, source=calendar.source,
            revision=calendar.revision, license_claim=calendar.license_claim,
            as_of=calendar.as_of, expected_sha256=expected_calendar_sha256,
        )
        previous = _day(previous_session)
        following = _day(next_session)
        mark = _instant(final_mark_at)
        decision = _instant(rollover_at)
        available = _instant(verified.as_of)
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("INVALID_ROLLOVER_CALENDAR_EVIDENCE") from exc

    sessions = tuple(day for day in verified.days if day.kind != "CLOSED")
    pair = next(
        ((a, b) for a, b in zip(sessions, sessions[1:])
         if a.day == previous and b.day == following),
        None,
    )
    if pair is None:
        raise ValueError("NONADJACENT_EXCHANGE_SESSIONS")
    prior, successor = pair
    if prior.venue_halts or successor.venue_halts:
        raise ValueError("ROLLOVER_VENUE_HALT_UNSUPPORTED")
    # A full-day halt or emergency closure between the two open sessions
    # is not an ordinary holiday/weekend gap. Until independently reconciled,
    # do not allow it to disappear from this conservative preflight.
    if any(previous < day.day < following and day.closure_reason in
           ("FULL_DAY_HALT", "EMERGENCY_CLOSURE") for day in verified.days):
        raise ValueError("ROLLOVER_VENUE_HALT_UNSUPPORTED")
    close = _instant(prior.closes_at)
    opening = _instant(successor.opens_at)
    if available > decision:
        raise ValueError("ROLLOVER_CALENDAR_LOOKAHEAD")
    if mark != close or not close <= decision <= opening:
        raise ValueError("ROLLOVER_OUTSIDE_VERIFIED_WINDOW")
    return RolloverCalendarWindow(previous_session, next_session, close,
                                  opening, verified.sha256, verified.venue_mic)
