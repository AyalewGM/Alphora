"""Synthetic-only regression for bounded, causal signal history."""
import unittest
from datetime import date, timedelta
from decimal import Decimal as D
from unittest.mock import patch

from alphora.research import backtest as backtest_module


class BoundedHistoryTests(unittest.TestCase):
    def test_signal_receives_only_required_observed_closes(self):
        m = backtest_module
        bars = []
        for i in range(90):
            opening = D(100 + (i * 7) % 23)
            closing = opening + D(i % 5 - 2)
            bars.append(m.Bar(date(2025, 1, 1) + timedelta(days=i),
                              opening, max(opening, closing),
                              min(opening, closing), closing, 1000000))
        for strategy in ("trend", "momentum", "mean_reversion", "buy_hold"):
            for lookback in (2, 20, 100):
                with self.subTest(strategy=strategy, lookback=lookback):
                    # Replay the former full-prefix algorithm as a reference
                    # while keeping the exact same ledger and report code.
                    original = m.signal
                    prefixes = iter(range(1, len(bars)))

                    def full_prefix(_closes, name, length):
                        i = next(prefixes)
                        return original([b.close for b in bars[:i]], name, length)

                    with patch.object(m, "signal", side_effect=full_prefix):
                        expected = m.backtest(bars, strategy, lookback=lookback)
                    with patch.object(m, "signal", wraps=original) as spy:
                        observed = m.backtest(bars, strategy, lookback=lookback)
                    self.assertEqual(observed, expected)
                    self.assertEqual(spy.call_count, len(bars) - 1)
                    for i, call in enumerate(spy.call_args_list, 1):
                        self.assertEqual(call.args[0], [b.close for b in
                            bars[max(0, i-lookback-1):i]])


if __name__ == "__main__":
    unittest.main()
