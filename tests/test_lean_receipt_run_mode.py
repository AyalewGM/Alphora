"""Synthetic-only regression for the LEAN receipt mode type boundary."""
from dataclasses import replace
from datetime import date
import unittest

from alphora.research.lean_evidence import (
    LeanBacktestReceipt, receipt_fingerprint, validate_receipt, verify_repeat,
)


class ModeImpostor(str):
    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False


class UnexpectedComparison:
    def __ne__(self, other):
        raise AssertionError("invalid mode must not be compared")


class LeanReceiptRunModeTests(unittest.TestCase):
    def setUp(self):
        self.receipt = LeanBacktestReceipt(
            run_mode="backtest", benchmark_mode="strategy",
            start_session=date(2025, 1, 2), end_session=date(2025, 1, 3),
            cli_version="1.2.3", engine_image_digest="sha256:" + "a" * 64,
            algorithm_sha256="b" * 64, data_sha256="c" * 64,
            calendar_sha256="d" * 64, corporate_actions_sha256="e" * 64,
            license_receipt_sha256="f" * 64, settings_sha256="0" * 64,
            input_manifest_sha256="1" * 64, output_sha256="2" * 64,
        )

    def test_reject_noncanonical_mode_before_comparison(self):
        for mode in (ModeImpostor("live"), ModeImpostor("paper"),
                     ModeImpostor("backtest"), UnexpectedComparison(),
                     None, 1, True, b"backtest", "live", "paper"):
            with self.subTest(mode=type(mode), value=repr(mode)):
                receipt = replace(self.receipt, run_mode=mode)
                with self.assertRaisesRegex(ValueError, "^UNSAFE_LEAN_RUN_MODE$"):
                    validate_receipt(receipt)
                with self.assertRaisesRegex(ValueError, "^UNSAFE_LEAN_RUN_MODE$"):
                    receipt_fingerprint(receipt)
                with self.assertRaisesRegex(ValueError, "^UNSAFE_LEAN_RUN_MODE$"):
                    verify_repeat(self.receipt, receipt)

    def test_plain_backtest_mode_preserves_receipt(self):
        validate_receipt(self.receipt)
        self.assertEqual(verify_repeat(self.receipt, replace(self.receipt)),
                         receipt_fingerprint(self.receipt))


if __name__ == "__main__":
    unittest.main()
