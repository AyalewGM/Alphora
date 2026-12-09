"""Synthetic calendar checks, not independently authenticated exchange evidence."""
from dataclasses import replace
from datetime import date, datetime, timezone
import unittest
from zoneinfo import ZoneInfo

from alphora.research.session_calendar import VenueDay, VenueHalt, inspect_session_calendar
from alphora.session_rollover_calendar import verify_rollover_calendar


ET = ZoneInfo("America/New_York")


def at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


class RolloverCalendarTests(unittest.TestCase):
    def setUp(self):
        # Synthetic Friday early-close, weekend and Monday regular session.
        self.days = (
            VenueDay(date(2026, 11, 27), "EARLY_CLOSE", at(27, 9, 30),
                     at(27, 13), at(26, 12)),
            VenueDay(date(2026, 11, 28), "CLOSED", None, None,
                     at(26, 12), "WEEKEND"),
            VenueDay(date(2026, 11, 29), "CLOSED", None, None,
                     at(26, 12), "WEEKEND"),
            VenueDay(date(2026, 11, 30), "REGULAR", at(30, 9, 30),
                     at(30, 16), at(26, 12)),
        )
        self.calendar = self.receipt(self.days)

    def receipt(self, days, as_of=None):
        return inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[-1].day,
            source="synthetic", revision="1", license_claim="synthetic",
            as_of=at(26, 13) if as_of is None else as_of,
        )

    def check(self, **overrides):
        args = dict(calendar=self.calendar,
                    expected_calendar_sha256=self.calendar.sha256,
                    expected_venue_mic="XNYS",
                    previous_session="2026-11-27", next_session="2026-11-30",
                    final_mark_at=at(27, 13), rollover_at=at(30, 9, 30))
        args.update(overrides)
        return verify_rollover_calendar(**args)

    def test_adjacent_across_weekend_early_close_and_utc_alias(self):
        window = self.check()
        self.assertEqual(window.previous_close_utc, at(27, 13).astimezone(timezone.utc))
        self.assertEqual(window.next_open_utc, at(30, 9, 30).astimezone(timezone.utc))
        self.assertEqual(window, self.check(
            final_mark_at=at(27, 13).astimezone(timezone.utc),
            rollover_at=at(30, 9, 30).astimezone(timezone.utc)))

    def test_wrong_pin_venue_or_changed_contents(self):
        for overrides in (
            {"expected_calendar_sha256": "0" * 64},
            {"expected_venue_mic": "XNAS"},
            {"calendar": replace(self.calendar, revision="2")},
            {"calendar": replace(self.calendar, days=self.days[:-1])},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.check(**overrides)

    def test_closed_missing_and_nonadjacent_sessions(self):
        for changes in (
            {"next_session": "2026-11-28"},
            {"next_session": "2026-12-01"},
            {"previous_session": "2026-11-30", "next_session": "2026-11-27"},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "NONADJACENT_EXCHANGE_SESSIONS"):
                self.check(**changes)
        # Three consecutive open sessions: skipping the middle must fail.
        days = tuple(VenueDay(date(2026, 11, d), "REGULAR", at(d, 9, 30),
                              at(d, 16), at(22, 12)) for d in (23, 24, 25))
        receipt = self.receipt(days)
        with self.assertRaisesRegex(ValueError, "NONADJACENT_EXCHANGE_SESSIONS"):
            self.check(calendar=receipt, expected_calendar_sha256=receipt.sha256,
                       previous_session="2026-11-23", next_session="2026-11-25",
                       final_mark_at=at(23, 16), rollover_at=at(25, 9, 30))

    def test_wrong_final_mark_or_decision_window(self):
        for changes in (
            {"final_mark_at": at(27, 12, 59)},
            {"final_mark_at": at(27, 16)},
            {"rollover_at": at(27, 12, 59)},
            {"rollover_at": at(30, 9, 31)},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "ROLLOVER_OUTSIDE_VERIFIED_WINDOW"):
                self.check(**changes)

    def test_future_calendar_and_halted_session(self):
        future = self.receipt(self.days, as_of=at(30, 10))
        with self.assertRaisesRegex(ValueError, "ROLLOVER_CALENDAR_LOOKAHEAD"):
            self.check(calendar=future, expected_calendar_sha256=future.sha256)
        halted_day = replace(self.days[0], venue_halts=(
            VenueHalt(at(27, 10), at(27, 11)),))
        halted = self.receipt((halted_day,) + self.days[1:])
        with self.assertRaisesRegex(ValueError, "ROLLOVER_VENUE_HALT_UNSUPPORTED"):
            self.check(calendar=halted, expected_calendar_sha256=halted.sha256)

    def test_intervening_exceptional_closure_is_not_a_normal_gap(self):
        prior = VenueDay(date(2026, 11, 23), "REGULAR", at(23, 9, 30),
                         at(23, 16), at(22, 12))
        successor = VenueDay(date(2026, 11, 25), "REGULAR", at(25, 9, 30),
                             at(25, 16), at(22, 12))
        for reason in ("HOLIDAY", "FULL_DAY_HALT", "EMERGENCY_CLOSURE"):
            with self.subTest(reason=reason):
                gap = VenueDay(date(2026, 11, 24), "CLOSED", None, None,
                               at(22, 12), reason)
                calendar = self.receipt((prior, gap, successor),
                                        as_of=at(22, 13))
                args = dict(calendar=calendar,
                            expected_calendar_sha256=calendar.sha256,
                            previous_session="2026-11-23",
                            next_session="2026-11-25",
                            final_mark_at=at(23, 16),
                            rollover_at=at(25, 9, 30))
                if reason == "HOLIDAY":
                    self.assertEqual(self.check(**args).next_session,
                                     "2026-11-25")
                else:
                    with self.assertRaisesRegex(
                            ValueError, "ROLLOVER_VENUE_HALT_UNSUPPORTED"):
                        self.check(**args)

    def test_naive_time_and_bad_session_rejected(self):
        for changes in (
            {"final_mark_at": at(27, 13).replace(tzinfo=None)},
            {"next_session": "20261130"},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "INVALID_ROLLOVER_CALENDAR_EVIDENCE"):
                self.check(**changes)
