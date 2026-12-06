"""Synthetic prediction control tests; no market or broker data."""
from dataclasses import replace
from datetime import date, timedelta
from fractions import Fraction
import unittest

from alphora.research.synthetic_baseline import (
    SyntheticBaselineInput, evaluate_synthetic_baselines, synthetic_input_sha256,
)


class SyntheticBaselineTests(unittest.TestCase):
    def setUp(self):
        self.spec = SyntheticBaselineInput(
            tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(12)),
            tuple(range(1, 9)), 3, 2, 1, 0, 3,
        )

    def run_spec(self, spec):
        return evaluate_synthetic_baselines(
            spec, expected_input_sha256=synthetic_input_sha256(spec))

    def test_exact_controls_and_deterministic_replay(self):
        first = self.run_spec(self.spec)
        second = self.run_spec(self.spec)
        self.assertEqual(first, second)
        self.assertEqual(len(first.folds), 2)
        a, b = first.folds
        self.assertEqual((a.test_start, a.test_stop), (4, 6))
        self.assertEqual(a.train_mean_bps, Fraction(2))
        self.assertEqual(a.zero_mse_bps_squared, Fraction(61, 2))
        self.assertEqual(a.train_mean_mse_bps_squared, Fraction(25, 2))
        self.assertEqual(b.train_mean_bps, Fraction(4))
        self.assertEqual(b.train_mean_mse_bps_squared, Fraction(25, 2))
        self.assertEqual(first.scope, "SYNTHETIC_PREDICTION_ONLY_CALLER_ATTESTED")

    def test_current_test_labels_do_not_fit_current_fold(self):
        original = self.run_spec(self.spec)
        changed = self.run_spec(replace(
            self.spec, preholdout_labels_bps=(1, 2, 3, 4, -50, -60, 7, 8)))
        self.assertEqual(original.folds[0].train_mean_bps,
                         changed.folds[0].train_mean_bps)
        self.assertNotEqual(original.folds[0].train_mean_mse_bps_squared,
                            changed.folds[0].train_mean_mse_bps_squared)
        self.assertNotEqual(original.output_sha256, changed.output_sha256)

    def test_pin_rejects_changed_labels_and_fold_configuration(self):
        pin = synthetic_input_sha256(self.spec)
        for changed in (
            replace(self.spec, preholdout_labels_bps=(0, 2, 3, 4, 5, 6, 7, 8)),
            replace(self.spec, embargo_sessions=1),
        ):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "PIN_MISMATCH"):
                    evaluate_synthetic_baselines(changed, expected_input_sha256=pin)
        with self.assertRaisesRegex(ValueError, "PIN_REQUIRED"):
            evaluate_synthetic_baselines(self.spec, expected_input_sha256=None)

    def test_no_holdout_maturing_labels_and_no_unreserved_holdout(self):
        for changed in (
            replace(self.spec, preholdout_labels_bps=tuple(range(1, 10))),
            replace(self.spec, preholdout_labels_bps=tuple(range(1, 8))),
        ):
            with self.assertRaisesRegex(ValueError, "PREHOLDOUT_LABEL_COVERAGE"):
                synthetic_input_sha256(changed)
        with self.assertRaisesRegex(ValueError, "INVALID_SYNTHETIC_BASELINE_INPUT"):
            synthetic_input_sha256(replace(self.spec, holdout_sessions=0))

    def test_rejects_non_integer_and_unbounded_labels(self):
        for invalid in (True, 1.0, 1_000_001):
            with self.subTest(invalid=invalid):
                changed = replace(self.spec, preholdout_labels_bps=(
                    invalid, 2, 3, 4, 5, 6, 7, 8))
                with self.assertRaisesRegex(ValueError, "INVALID_SYNTHETIC_BASELINE_INPUT"):
                    synthetic_input_sha256(changed)
