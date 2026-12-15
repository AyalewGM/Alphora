"""Exact cent validation for inert proposals, never execution authorization."""
import unittest
from decimal import (Decimal as D, Inexact, Rounded, ROUND_DOWN, ROUND_UP,
                     ROUND_HALF_EVEN, localcontext)

from alphora.paper_config import PaperRiskConfig


class TestPaperConfigCentContext(unittest.TestCase):
    def test_constructor_and_wire_domain_independent_of_context(self):
        valid = (
            "100000", "100000.00", "100000.0000", "0.0100", "1.2300",
            "0.01", "1e63", "9" * 64,
        )
        invalid = (
            "1e64", "1e-62", "0.001", "100000.001", "0", "-0.01",
            "NaN", "Infinity", "9" * 65, "1e-1000000", "1e1000000",
        )
        # The expanded 64-digit form already fits the v1 wire domain.
        # Check both forms against the same existing canonical receipt.
        canonical = {s: format(D(s), "f") for s in valid}
        for s, literal in canonical.items():
            if "." in literal:
                canonical[s] = literal.rstrip("0").rstrip(".")
        wire = PaperRiskConfig().to_wire()
        references = {
            s: PaperRiskConfig.from_wire(
                {**wire, "starting_equity_usd": literal}
            ).receipt() for s, literal in canonical.items()
        }
        for precision in (1, 3, 28, 80):
            for rounding in (ROUND_DOWN, ROUND_UP, ROUND_HALF_EVEN):
                for rounded in (False, True):
                    for inexact in (False, True):
                        for emax in (5, 999999):
                            with localcontext() as ctx:
                                ctx.prec = precision
                                ctx.rounding = rounding
                                ctx.traps[Rounded] = rounded
                                ctx.traps[Inexact] = inexact
                                ctx.Emax = emax
                                for s in valid:
                                    with self.subTest(
                                        s=s, precision=precision,
                                        rounding=rounding, rounded=rounded,
                                        inexact=inexact, emax=emax,
                                    ):
                                        proposal = PaperRiskConfig(starting_equity_usd=D(s))
                                        self.assertEqual(proposal.receipt(), references[s])
                                        decoded = PaperRiskConfig.from_wire(proposal.to_wire())
                                        self.assertEqual(decoded, proposal)
                                        self.assertEqual(decoded.receipt(), references[s])
                                for s in invalid:
                                    with self.subTest(
                                        s=s, precision=precision,
                                        rounding=rounding, rounded=rounded,
                                        inexact=inexact, emax=emax,
                                    ):
                                        with self.assertRaisesRegex(
                                            ValueError, "INVALID_PAPER_RISK_CONFIG"
                                        ):
                                            PaperRiskConfig(starting_equity_usd=D(s))

    def test_noncanonical_padding_and_fractional_cent_wire(self):
        wire = PaperRiskConfig().to_wire()
        with localcontext() as ctx:
            ctx.prec = 1
            ctx.traps[Rounded] = ctx.traps[Inexact] = True
            self.assertEqual(
                PaperRiskConfig.from_wire({**wire, "starting_equity_usd": "100000.0000"})
                .receipt(), PaperRiskConfig.from_wire(wire).receipt()
            )
            with self.assertRaisesRegex(ValueError, "INVALID_PAPER_RISK_CONFIG"):
                PaperRiskConfig.from_wire({**wire, "starting_equity_usd": "100000.001"})


if __name__ == "__main__":
    unittest.main()
