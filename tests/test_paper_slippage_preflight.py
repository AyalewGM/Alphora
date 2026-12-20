"""Offline-only regression for Devin #220: invalid matching configuration."""
import unittest
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D, localcontext

from alphora.broker.base import DispatchRequest
from alphora.broker.paper import PaperBrokerAdapter


class SlippagePreflightTests(unittest.TestCase):
    def test_unrepresentable_factors_rejected_at_construction(self):
        with localcontext() as ctx:
            ctx.prec = 50
            recurring = D(100) / D(3)
        for bps in (recurring, D("1e-50")):
            for precision in (3, 28, 80):
                with self.subTest(bps=bps, precision=precision):
                    with localcontext() as ctx:
                        ctx.prec = precision
                        with self.assertRaisesRegex(
                            ValueError, "^INVALID_PAPER_VENUE_CONFIG$"
                        ):
                            PaperBrokerAdapter(slippage_bps=bps)

    def test_representable_fractional_bps_keep_exact_simulated_settlement(self):
        t0 = datetime(2026, 12, 18, 15, tzinfo=timezone.utc)
        for precision in (3, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                venue = PaperBrokerAdapter(
                    slippage_bps=D("33.3333333333"), fee_per_order=D("1")
                )
                buy = venue.dispatch(DispatchRequest("SPY", "BUY", 1, D("51")),
                                     client_order_id="synthetic-buy")
                self.assertTrue(buy.accepted)
                self.assertEqual(venue.account_snapshot().reserved_cash, D("52"))
                fills = venue.advance({"SPY": D("50")}, at=t0)
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0].price, D("50.17"))
                sell = venue.dispatch(DispatchRequest("SPY", "SELL", 1, D("49")),
                                      client_order_id="synthetic-sell")
                self.assertTrue(sell.accepted)
                fills = venue.advance({"SPY": D("50")}, at=t0 + timedelta(seconds=1))
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0].price, D("49.83"))
                self.assertEqual(venue.account_snapshot().cash, D("99997.66"))
                self.assertEqual(venue.account_snapshot().reserved_cash, D(0))
                self.assertEqual(venue.positions(), ())


if __name__ == "__main__":
    unittest.main()
