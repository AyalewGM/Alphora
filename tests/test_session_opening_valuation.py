"""Synthetic opening valuation contract tests, not operational rollover."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
import hashlib
import json
import unittest
from zoneinfo import ZoneInfo

from alphora._exact_valuation import scaled, policy_scaled, loss_required
from alphora._session_opening_valuation import OpeningMark, inspect_opening_valuation
from alphora.paper_config import PaperRiskConfig
from alphora.research.session_calendar import VenueDay, inspect_session_calendar
from alphora.session_equity import SessionEquityState

ET = ZoneInfo("America/New_York")
A, B, C, M = (c * 64 for c in "abcd")


class OpeningValuationTests(unittest.TestCase):
    def setUp(self):
        self.close = datetime(2026, 11, 27, 13, tzinfo=ET)
        self.open = datetime(2026, 11, 30, 9, 30, tzinfo=ET)
        available = datetime(2026, 11, 26, 12, tzinfo=ET)
        days = (
            VenueDay(date(2026, 11, 27), "EARLY_CLOSE",
                     self.close.replace(hour=9, minute=30), self.close, available),
            VenueDay(date(2026, 11, 28), "CLOSED", None, None, available, "WEEKEND"),
            VenueDay(date(2026, 11, 29), "CLOSED", None, None, available, "WEEKEND"),
            VenueDay(date(2026, 11, 30), "REGULAR", self.open,
                     self.open.replace(hour=16, minute=0), available),
        )
        self.calendar = inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[-1].day,
            source="synthetic", revision="1", license_claim="synthetic",
            as_of=available)
        policy = PaperRiskConfig()
        self.prior = SessionEquityState(
            "2026-11-27", D("100000"), D("100000"), A, B, 1, 1,
            False, policy, policy.receipt())

    def pin(self, price, equity):
        # Independent fixture serialization; do not obtain the expected pin
        # from the function under test.
        payload = {
            "domain": "alphora-paper-opening-valuation-v1",
            "previous_session": "2026-11-27", "next_session": "2026-11-30",
            "previous_revision": 1, "previous_opening_receipt": A,
            "previous_mark_receipt": B, "previous_opening_equity": "100000",
            "previous_close_equity": "100000",
            "policy_receipt": self.prior.policy_receipt,
            "predecessor_financial_receipt": C,
            "calendar_receipt": self.calendar.sha256, "venue": "XNYS",
            "previous_close_at": self.close.astimezone(timezone.utc).isoformat(),
            "opening_at": self.open.astimezone(timezone.utc).isoformat(),
            "cash": "90000", "positions": [["ABC", 100, price, M]],
            "opening_equity": equity,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
            separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()

    def check(self, price="150", equity="105000", **changes):
        args = dict(prior=self.prior, next_session="2026-11-30",
                    calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                    expected_venue_mic="XNYS", final_mark_at=self.close,
                    opening_at=self.open, cash=D("90000"), positions=(("ABC", 100),),
                    marks=(OpeningMark("ABC", D(price), self.open, M),),
                    predecessor_financial_receipt=C, expected_revision=1,
                    expected_evidence_receipt=self.pin(price, equity))
        args.update(changes)
        return inspect_opening_valuation(**args)

    def test_overnight_change_and_exact_intraday_loss_boundaries(self):
        for price, opening, gap, cases in (
            ("150", "105000", "5000", (("102000", True), ("102900", True),
                                        ("102900.01", False), ("102899.99", True))),
            ("50", "95000", "-5000", (("93100", True), ("93100.01", False),
                                      ("93099.99", True))),
        ):
            with self.subTest(opening=opening), localcontext() as ctx:
                ctx.prec = 3
                result = self.check(price, opening)
                self.assertEqual(result.opening_equity, D(opening))
                self.assertEqual(result.overnight_change, D(gap))
                for current, halted in cases:
                    self.assertEqual(loss_required(scaled(result.opening_equity),
                        scaled(D(current)), policy_scaled(D(".02"))), halted)

    def test_missing_duplicate_stale_or_extra_marks_rejected(self):
        valid = OpeningMark("ABC", D("150"), self.open, M)
        for changes in (
            {"marks": ()},
            {"positions": (("ABC", 100), ("ABC", 100)), "marks": (valid, valid)},
            {"marks": (replace(valid, observed_at=self.open - timedelta(seconds=1)),)},
            {"marks": (replace(valid, observed_at=self.open + timedelta(seconds=1)),)},
            {"marks": (replace(valid, symbol="XYZ"),)},
            {"marks": (replace(valid, source_receipt="bad"),)},
            {"positions": (("ABC", True),)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_pin_binds_financial_lineage_calendar_policy_and_values(self):
        for changes in (
            {"cash": D("90001")},
            {"expected_revision": 2},
            {"expected_evidence_receipt": "0" * 64},
            {"predecessor_financial_receipt": "0" * 64},
            {"expected_calendar_sha256": "0" * 64},
            {"expected_venue_mic": "XNAS"},
            {"next_session": "2026-11-29"},
            {"prior": replace(self.prior, policy_receipt="0" * 64)},
            {"prior": replace(self.prior, last_mark_receipt="0" * 64)},
            {"opening_at": self.open - timedelta(seconds=1)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_prior_safety_veto_and_noncent_opening_fail_closed(self):
        for prior in (
            replace(self.prior, halted=True),
            replace(self.prior, permanent_veto_reason="FATAL"),
            replace(self.prior, last_equity=D("98000")),
        ):
            with self.subTest(prior=prior), self.assertRaises(ValueError):
                self.check(prior=prior)
        with self.assertRaises(ValueError):
            self.check(marks=(OpeningMark("ABC", D("150.00001"), self.open, M),))

    def test_exact_repeat_is_read_only_and_same_result(self):
        self.assertEqual(self.check(), self.check())
        self.assertEqual(self.prior.revision, 1)
        self.assertFalse(self.prior.halted)
