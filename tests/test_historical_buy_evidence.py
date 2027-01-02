from dataclasses import replace
from decimal import Decimal as D, Inexact, Rounded, localcontext
import unittest

from alphora._historical_buy_evidence import (
    _CashOnlyBuyEvidence, _cash_only_buy_digest, _require_cash_only_buy_evidence,
)
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2


def digest(n):
    return format(n, "064x")


def sample(**changes):
    row = _ReceiptV2(("portfolio", "authority", "epoch", "session"), 2, 3, 1,
                     "admit-buy", "instance", digest(9), digest(1), digest(2),
                     digest(3), digest(4), "new-order")
    row = replace(row, request_digest=_request_digest_v2(row))
    return replace(_CashOnlyBuyEvidence(row, D("100000"), D("100000"), False,
                                       "ABC", 100, D("100"), D("95"), D("0"), ()),
                   **changes)


class HistoricalBuyEvidenceTests(unittest.TestCase):
    def verify(self, evidence):
        # Synthetic pin only, never a trusted source.
        return _require_cash_only_buy_evidence(
            evidence, expected_digest=_cash_only_buy_digest(evidence))

    def test_exact_risk_and_exposure_under_hostile_precision(self):
        for precision in (3, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                ctx.traps[Inexact] = ctx.traps[Rounded] = True
                self.assertIsNone(self.verify(sample()))
                self.assertIsNone(self.verify(sample(
                    quantity=40, stop=D("87.50"),
                    pending=(("old", "ABC", 60, D("100"), D("0")),))))
                for bad in (
                    sample(quantity=200),
                    sample(quantity=1100),
                    sample(stop=D("94")),
                    sample(fee=D("0.01")),
                    sample(quantity=40, stop=D("90"), fee=D("0.01"),
                           pending=(("old", "ABC", 60, D("100"), D("0")),)),
                    sample(quantity=40, stop=D("90"),
                           pending=(("old", "ABC", 60, D("99"), D("60.01")),)),
                    sample(quantity=40, stop=D("90"),
                           pending=(("old", "XYZ", 1000, D("100"), D("0")),)),
                ):
                    with self.assertRaises(ValueError):
                        self.verify(bad)

    def test_loss_and_sticky_halt(self):
        for opening, cash, halted, denied in (
            ("105000", "102000", False, True),
            ("105000", "102900.01", False, False),
            ("105000", "102900", False, True),
            ("105000", "102899.99", False, True),
            ("95000", "93100.01", False, False),
            ("95000", "93100", False, True),
            ("95000", "93099.99", False, True),
            ("100000", "101000", True, True),
        ):
            with self.subTest(opening=opening, cash=cash, halted=halted):
                ev = sample(opening=D(opening), cash=D(cash), halted=halted, quantity=1)
                if denied:
                    with self.assertRaises(ValueError):
                        self.verify(ev)
                else:
                    self.assertIsNone(self.verify(ev))

    def test_original_pin_binds_receipt_and_terms(self):
        ev = sample(quantity=10)
        pin = _cash_only_buy_digest(ev)
        row = replace(ev.receipt, instance="other")
        row = replace(row, request_digest=_request_digest_v2(row))
        for altered in (replace(ev, receipt=row), replace(ev, cash=D("100001")),
                        replace(ev, stop=D("96")), replace(ev, fee=D("0.01")),
                        replace(ev, pending=(("old", "XYZ", 1, D("1"), D("0")),))):
            with self.assertRaises(ValueError):
                _require_cash_only_buy_evidence(altered, expected_digest=pin)
        self.assertIsNone(_require_cash_only_buy_evidence(ev, expected_digest=pin))

    def test_invalid_expected_digest_rejected(self):
        ev = sample(quantity=10)
        pin = _cash_only_buy_digest(ev)
        for bad in (None, 123, True, b"0" * 64, "0" * 63, "0" * 65,
                    "G" * 64, pin.upper(), "0" * 64):
            with self.subTest(pin=bad), self.assertRaises(ValueError):
                _require_cash_only_buy_evidence(ev, expected_digest=bad)
        self.assertIsNone(_require_cash_only_buy_evidence(ev, expected_digest=pin))

    def test_malformed_and_duplicate_pending_rejected(self):
        for ev in (sample(quantity=True), sample(fee=D("NaN")),
                   sample(limit=D("100.001")), sample(halted=0),
                   sample(pending=(("new-order", "ABC", 1, D("1"), D("0")),)),
                   sample(pending=(("a", "ABC", 1, D("1"), D("0")),)*2)):
            with self.assertRaises(ValueError):
                self.verify(ev)
