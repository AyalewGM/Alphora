"""Author regressions: actual pure modules, no persistence or broker."""
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D, Inexact, Rounded, localcontext
from fractions import Fraction
from zoneinfo import ZoneInfo

from alphora._exact_valuation import (
    UNIT, AGGREGATE_CAP, scaled, encode_valuation, decode_valuation,
    decode_legacy_cent, as_decimal, loss_required, policy_scaled,
)
from alphora.offline_portfolio_mark import (
    HeldPosition, PortfolioMarkInput, SourceQuote, mark_reconciled_paper_portfolio,
)
from alphora.risk import BuyProposal, PaperAccount, RiskPolicy, validate_buy

NOW = datetime(2026, 11, 9, 10, tzinfo=ZoneInfo("America/New_York"))
SESSION = "2026-11-09"
ORDER = BuyProposal("SPY", D("1"), D("100"), D("99"))


def marked(opening, cash, bid=None, ask=None, prior=False, policy=RiskPolicy()):
    positions = () if bid is None else (HeldPosition("SPY", 1),)
    quotes = () if bid is None else (SourceQuote("SPY", bid, ask, NOW, True),)
    return mark_reconciled_paper_portfolio(
        PortfolioMarkInput(SESSION, opening, cash, positions, True, True, prior),
        quotes, as_of=NOW, session_verified=True, policy=policy,
    )


class ExactValuationTests(unittest.TestCase):
    def test_exact_wire_bounds_and_legacy(self):
        for source in ("0", "95000.0001", "0." + "0"*61 + "1",
                       "9"*78 + "." + "9"*62):
            value = scaled(D(source))
            self.assertEqual(decode_valuation(encode_valuation(value)), value)
            self.assertEqual(as_decimal(value), D(source))
        for malformed in ("", "00", "1.0", "1e0", "-0", " 1", "１",
                          "0." + "0"*62 + "1", "9"*143, "NaN"):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                decode_valuation(malformed)
        for text in ("100000.00", "1E+5", "100000.0000"):
            self.assertEqual(decode_legacy_cent(text), 100000*UNIT)
        self.assertEqual(decode_legacy_cent("-0E+999999"), 0)
        for text in ("NaN", "1e999999", "0.001", "-1"):
            with self.assertRaises(ValueError):
                decode_legacy_cent(text)
        for value in (D("1e999999"), D("1e-999999"), D("NaN"),
                      D("9"*143), D("-1")):
            with self.assertRaises(ValueError):
                scaled(value)
        with self.assertRaises(ValueError):
            encode_valuation(AGGREGATE_CAP)
        with self.assertRaises(ValueError):
            loss_required(100*UNIT, 98*UNIT, UNIT//50+1)

    def test_context_independent_mark_and_buy(self):
        cases = (
            ("105000","102000",None,None,True),
            ("105000","102900",None,None,True),
            ("105000","102900.01",None,None,False),
            ("95000","93099.99",None,None,True),
            ("95000","93100",None,None,True),
            ("95000","93100.01",None,None,False),
            ("95000.0001","93100","0.000098","0.000098",True),
            ("95000.0001","93100","0.000099","0.000099",False),
            ("100000","99990","10."+"0"*60+"1","10."+"0"*60+"2",False),
        )
        for prec in (1, 28, 80):
            for prior in (False, True):
                with localcontext() as ctx:
                    ctx.prec = prec
                    ctx.Emin = -2
                    ctx.Emax = 2
                    ctx.traps[Inexact] = True
                    ctx.traps[Rounded] = True
                    for o,c,b,a,expected in cases:
                        with self.subTest(prec=prec, prior=prior, opening=o, cash=c, bid=b):
                            result = marked(D(o), D(c), D(b) if b else None,
                                            D(a) if a else None, prior)
                            self.assertTrue(result.valid, result.reason)
                            self.assertEqual(result.halt_required, expected or prior)
                            self.assertEqual(Fraction(result.account.day_pnl),
                                Fraction(D(c)) + (Fraction(D(b)) if b else 0) - Fraction(D(o)))
                            decision = validate_buy(result.account, ORDER,
                                                    expected_session_id=SESSION)
                            self.assertEqual(decision.permitted, not (expected or prior))
                            if expected or prior:
                                self.assertEqual(decision.reason, "DAILY_LOSS_HALT")

    def test_exact_tightened_fraction_and_hard_caps(self):
        policy = RiskPolicy(daily_loss_fraction=D("0.01999994"))
        result = marked(D("95000"), D("93090"), D("10.0057"), D("10.0057"), policy=policy)
        self.assertTrue(result.valid)
        self.assertTrue(result.halt_required)
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), SESSION)
        base = BuyProposal("SPY", D("20"), D("500"), D("475"))
        for prec in (1, 28, 80):
            with localcontext() as ctx:
                ctx.prec = prec
                ctx.traps[Inexact] = ctx.traps[Rounded] = True
                self.assertTrue(validate_buy(account, base, expected_session_id=SESSION).permitted)
                for proposal, reason in (
                    (replace(base, stop_price=D("474."+"9"*60)), "TRADE_RISK_EXCEEDED"),
                    (replace(base, existing_instrument_value=D("1e-62")), "INSTRUMENT_ALLOCATION_EXCEEDED"),
                    (replace(base, pending_included_value=D("1e-62")), "INVALID_PENDING_POSITION"),
                ):
                    self.assertEqual(validate_buy(account, proposal,
                        expected_session_id=SESSION).reason, reason)

    def test_exact_spread_and_unrepresentable_inputs(self):
        self.assertTrue(marked(D("100000"), D("99900"), D("199"), D("201")).valid)
        self.assertFalse(marked(D("100000"), D("99900"), D("199"),
                                D("201."+"0"*59+"1")).valid)
        for bid in (D("1e-63"), D("1e1000000"), D("1e-1000000")):
            result = marked(D("100000"), D("99990"), bid, bid)
            self.assertFalse(result.valid)
            self.assertIsNone(result.account)
        self.assertFalse(marked(D("100000"), D("1e78")).valid)
        self.assertFalse(marked(D("100000"), D("99999.999")).valid)


if __name__ == "__main__":
    unittest.main()
