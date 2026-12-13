"""Pure guard regressions; no book, order dispatch, or session activation."""
import unittest
from dataclasses import replace
from decimal import Decimal as D, localcontext

from alphora.risk import BuyProposal, PaperAccount, RiskPolicy, validate_buy


class TestRiskPolicyConsumption(unittest.TestCase):
    def setUp(self):
        self.account = PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), "s")
        self.small = BuyProposal("SPY", D("1"), D("100"), D("99"))

    def decide(self, policy, account=None, proposal=None, **kwargs):
        return validate_buy(account or self.account, proposal or self.small,
                            expected_session_id="s", policy=policy, **kwargs)

    def test_mutated_above_cap_policy_cannot_authorize_buy(self):
        risk_order = BuyProposal("SPY", D("100"), D("50"), D("44"))
        exposure_order = BuyProposal("SPY", D("40"), D("50"), D("49"),
                                     D("9000"), D("9000"))
        for field, value, account, proposal, expected in (
            ("risk_per_trade_fraction", D("0.01"), self.account, risk_order, "TRADE_RISK_EXCEEDED"),
            ("max_instrument_fraction", D("0.20"), self.account, exposure_order,
             "INSTRUMENT_ALLOCATION_EXCEEDED"),
            ("daily_loss_fraction", D("0.03"),
             PaperAccount(D("102000"), D("105000"), D("102000"), D("-3000"), "s"),
             self.small, "DAILY_LOSS_HALT"),
            ("daily_loss_fraction", D("0.03"),
             PaperAccount(D("93100"), D("95000"), D("93100"), D("-1900"), "s"),
             self.small, "DAILY_LOSS_HALT"),
        ):
            with self.subTest(field=field, account=account):
                self.assertEqual(self.decide(RiskPolicy(), account, proposal).reason, expected)
                policy = RiskPolicy()
                object.__setattr__(policy, field, value)
                decision = self.decide(policy, account, proposal)
                self.assertEqual((decision.permitted, decision.reason), (False, "INVALID_RISK_POLICY"))

    def test_deleted_tightened_field_cannot_fall_back_to_class_default(self):
        for field, value in (("risk_per_trade_fraction", D("0.004")),
                             ("max_instrument_fraction", D("0.08")),
                             ("daily_loss_fraction", D("0.01"))):
            with self.subTest(field=field):
                policy = RiskPolicy(**{field: value})
                object.__delattr__(policy, field)
                decision = self.decide(policy)
                self.assertEqual((decision.permitted, decision.reason), (False, "INVALID_RISK_POLICY"))

    def test_malformed_policy_returns_veto_not_exception(self):
        for field in ("risk_per_trade_fraction", "max_instrument_fraction", "daily_loss_fraction"):
            for value in (None, True, 1, "0.001", D("NaN"), D("sNaN"), D("Infinity"),
                          D("0"), D("-0.001"), D("1e-100000")):
                with self.subTest(field=field, value=value):
                    policy = RiskPolicy()
                    object.__setattr__(policy, field, value)
                    decision = self.decide(policy)
                    self.assertEqual((decision.permitted, decision.reason), (False, "INVALID_RISK_POLICY"))

    def test_subclass_cannot_skip_policy_validation(self):
        class UnvalidatedPolicy(RiskPolicy):
            def __post_init__(self):
                pass

        policy = UnvalidatedPolicy(risk_per_trade_fraction=D("0.01"))
        proposal = BuyProposal("SPY", D("100"), D("50"), D("44"))
        decision = self.decide(policy, proposal=proposal)
        self.assertEqual((decision.permitted, decision.reason), (False, "INVALID_RISK_POLICY"))

    def test_canonical_policy_controls_and_loss_boundaries(self):
        for precision in (1, 3, 28, 50):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                default = RiskPolicy()
                tightened = RiskPolicy(D("0.004"), D("0.08"), D("0.01"))
                self.assertEqual(default.fingerprint(), "0.005|0.1")
                self.assertEqual(tightened.fingerprint(), "0.004|0.08|0.01")
                self.assertTrue(self.decide(default).permitted)
                self.assertTrue(self.decide(tightened).permitted)
                self.assertFalse(self.decide(tightened, replace(self.account, halted=True)).permitted)
                self.assertEqual(self.decide(default, mode="live").reason, "REAL_TRADING_DISABLED")
                for opening, mark, pnl, expected in (
                    ("105000", "102000", "-3000", False),
                    ("105000", "102899.99", "-2100.01", False),
                    ("105000", "102900.00", "-2100.00", False),
                    ("105000", "102900.01", "-2099.99", True),
                    ("95000", "93099.99", "-1900.01", False),
                    ("95000", "93100.00", "-1900.00", False),
                    ("95000", "93100.01", "-1899.99", True),
                ):
                    account = PaperAccount(D(mark), D(opening), D(mark), D(pnl), "s")
                    self.assertEqual(self.decide(default, account).permitted, expected)
                account = PaperAccount(D("99000"), D("100000"), D("99000"), D("-1000"), "s")
                self.assertEqual(self.decide(tightened, account).reason, "DAILY_LOSS_HALT")
                self.assertTrue(self.decide(default, account).permitted)
