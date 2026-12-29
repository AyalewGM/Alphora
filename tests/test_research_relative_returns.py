"""Synthetic exact-ledger boundary; no market data, broker or orders."""
from datetime import date
from decimal import Context, Decimal as D, localcontext
from math import sqrt
import unittest

from alphora.research.backtest import Bar, backtest
from alphora.research.benchmarks import _aligned_metrics


class RelativeReturnTests(unittest.TestCase):
    def test_nonzero_exact_ledger_gain_and_loss_preserved(self):
        # Deliberately extreme, exactly representable synthetic ledger:
        # one dollar movement against 9e27 opening equity. This is a
        # numerical boundary, not a plausible market/account scenario.
        initial = D("9e27")
        for opening, closing, sign in (("1", "2", 1), ("2", "1", -1)):
            a, b = D(opening), D(closing)
            bars = [
                Bar(date(2026, 1, 5), a, a, a, a, 1),
                Bar(date(2026, 1, 6), a, max(a, b), min(a, b), b, 1),
                # Second period is flat, making a rounded-to-zero first
                # return observable as a missing or biased Sharpe.
                Bar(date(2026, 1, 7), b, b, b, b, 1),
            ]
            with localcontext(Context(prec=28)):
                expected = D(sign) / initial
                expected_equity = initial + D(sign)
            for precision in (6, 28, 80):
                with self.subTest(sign=sign, precision=precision):
                    with localcontext() as ctx:
                        ctx.prec = precision
                        result = backtest(bars, "buy_hold", initial=initial,
                                          cost_bps=D(0),
                                          max_allocation=(D("2e-28") if sign == 1
                                                          else D("3e-28")))
                        aligned = _aligned_metrics(result.equity_curve)
                    self.assertEqual(result.transactions, 1)
                    self.assertEqual(result.final_equity, expected_equity)
                    self.assertEqual(result.total_return, expected)
                    self.assertEqual(aligned.total_return, expected)
                    self.assertAlmostEqual(result.sharpe, sign * sqrt(126))
                    self.assertAlmostEqual(aligned.sharpe, result.sharpe)
