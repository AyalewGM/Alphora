"""Synthetic-only run evidence binding; no external data or execution."""
from dataclasses import replace
from datetime import date, timedelta
import unittest

from alphora.research.synthetic_baseline import (
    SyntheticBaselineInput, synthetic_input_sha256,
)
from alphora.research.synthetic_run import (
    SyntheticRunPlan, environment_sha256, synthetic_plan_sha256,
    run_pinned_synthetic_controls,
)


class SyntheticRunTests(unittest.TestCase):
    def setUp(self):
        self.spec = SyntheticBaselineInput(
            tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(12)),
            tuple(range(1, 9)), 3, 2, 1, 0, 3,
        )
        self.env = b"synthetic environment receipt v1"
        self.plan = SyntheticRunPlan(
            "a" * 40, "b" * 40, environment_sha256(self.env),
            synthetic_input_sha256(self.spec),
        )
        self.pin = synthetic_plan_sha256(self.plan)

    def run_plan(self, plan=None, spec=None, **overrides):
        args = dict(expected_plan_sha256=self.pin,
                    observed_source_commit=self.plan.source_commit,
                    observed_source_tree=self.plan.source_tree,
                    environment_evidence=self.env)
        args.update(overrides)
        return run_pinned_synthetic_controls(
            self.plan if plan is None else plan,
            self.spec if spec is None else spec, **args)

    def test_exact_replay_binds_actual_baseline_result(self):
        from fractions import Fraction
        first = self.run_plan()
        self.assertEqual(first, self.run_plan())
        self.assertEqual(first.plan_sha256, self.pin)
        self.assertEqual(first.baseline.folds[0].zero_mse_bps_squared,
                         Fraction(61, 2))
        self.assertEqual(first.scope, "SYNTHETIC_RUN_CALLER_ATTESTED")
        changed_env = b"synthetic environment receipt v2"
        changed = replace(self.plan, environment_sha256=environment_sha256(changed_env))
        second = self.run_plan(changed, expected_plan_sha256=synthetic_plan_sha256(changed),
                               environment_evidence=changed_env)
        self.assertEqual(first.baseline, second.baseline)
        self.assertNotEqual(first.run_sha256, second.run_sha256)

    def test_plan_pin_rejects_rewritten_source_and_input(self):
        for changed in (replace(self.plan, source_commit="c" * 40),
                        replace(self.plan, source_tree="c" * 40),
                        replace(self.plan, baseline_input_sha256="c" * 64)):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "PLAN_PIN_MISMATCH"):
                    self.run_plan(changed)
        with self.assertRaisesRegex(ValueError, "PLAN_PIN_REQUIRED"):
            self.run_plan(expected_plan_sha256=None)

    def test_observed_checkout_and_environment_mismatch(self):
        for args in (dict(observed_source_commit="c" * 40),
                     dict(observed_source_tree="c" * 40)):
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, "CHECKOUT_MISMATCH"):
                    self.run_plan(**args)
        with self.assertRaisesRegex(ValueError, "ENVIRONMENT_MISMATCH"):
            self.run_plan(environment_evidence=self.env + b"\n")

    def test_actual_label_mutation_and_holdout_contamination(self):
        changed = replace(self.spec, preholdout_labels_bps=(0, 2, 3, 4, 5, 6, 7, 8))
        with self.assertRaisesRegex(ValueError, "BASELINE_PIN_MISMATCH"):
            self.run_plan(spec=changed)
        changed = replace(self.spec, preholdout_labels_bps=tuple(range(1, 10)))
        with self.assertRaisesRegex(ValueError, "PREHOLDOUT_LABEL_COVERAGE"):
            self.run_plan(spec=changed)

    def test_invalid_identifiers_and_environment_evidence(self):
        for changed in (replace(self.plan, source_tree="b" * 39),
                        replace(self.plan, environment_sha256="A" * 64),
                        replace(self.plan, baseline_input_sha256=None)):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "INVALID_SYNTHETIC_RUN_PLAN"):
                    synthetic_plan_sha256(changed)
        for evidence in (b"", "text", bytearray(b"x"), b"x" * 1_048_577):
            with self.subTest(kind=type(evidence), size=len(evidence)):
                with self.assertRaisesRegex(ValueError, "INVALID_ENVIRONMENT_EVIDENCE"):
                    environment_sha256(evidence)
