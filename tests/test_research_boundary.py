import ast
import pathlib
import runpy
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

class ResearchBoundaryTests(unittest.TestCase):
    def test_lean_example_is_importable_syntax(self):
        source=(ROOT/"research/lean_spy_baseline/main.py").read_text()
        ast.parse(source)

    def test_research_example_has_no_broker_commands(self):
        source=(ROOT/"research/lean_spy_baseline/main.py").read_text().lower()
        for forbidden in ("tradingclient(", "paper=false", "lean live", "api.alpaca.markets", "submit_order"):
            self.assertNotIn(forbidden, source)

    def test_documented_no_live_execution(self):
        text=(ROOT/"docs/LEAN_EVALUATION.md").read_text()
        self.assertIn("paper-api.alpaca.markets", text)
        self.assertIn("not a production LEAN implementation", text)

    def _load_sample(self):
        # No LEAN installation, broker, data provider or engine is loaded.
        imports = ModuleType("AlgorithmImports")
        imports.QCAlgorithm = object
        imports.Slice = object
        imports.Resolution = SimpleNamespace(DAILY="daily")
        imports.DataNormalizationMode = SimpleNamespace(ADJUSTED="adjusted")
        with patch.dict(sys.modules, {"AlgorithmImports": imports}):
            return runpy.run_path(str(ROOT / "research/lean_spy_baseline/main.py"))["AlphoraSpyBaseline"]

    def test_live_mode_rejected_before_either_callback_uses_engine(self):
        sample = self._load_sample()
        instance = SimpleNamespace(live_mode=True)
        for callback, args in ((sample.initialize, ()), (sample.on_data, (object(),))):
            with self.subTest(callback=callback.__name__):
                with self.assertRaisesRegex(RuntimeError, "LEAN_BACKTEST_ONLY"):
                    callback(instance, *args)

    def test_backtest_mode_preserves_sample_behavior_with_stubs(self):
        sample = self._load_sample()
        instance = Mock(live_mode=False, is_warming_up=False)
        security = Mock(symbol="SPY")
        instance.add_equity.return_value = security
        sample.initialize(instance)
        instance.set_cash.assert_called_once_with(100000)
        instance.add_equity.assert_called_once_with("SPY", "daily")
        instance.portfolio = {"SPY": SimpleNamespace(invested=False)}
        data = Mock()
        data.contains_key.return_value = True
        instance.is_warming_up = True
        sample.on_data(instance, data)
        instance.set_holdings.assert_not_called()
        instance.is_warming_up = False
        sample.on_data(instance, data)
        instance.set_holdings.assert_called_once_with("SPY", 0.10)
        instance.portfolio["SPY"].invested = True
        sample.on_data(instance, data)
        instance.set_holdings.assert_called_once()
