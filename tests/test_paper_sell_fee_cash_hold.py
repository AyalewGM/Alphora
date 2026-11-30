"""Cash-only simulator tests, independent of portfolio allocation."""
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
import unittest

from alphora.broker.base import DispatchRequest
from alphora.broker.paper import PaperBrokerAdapter


AT = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)


class SellFeeCashHoldTest(unittest.TestCase):
    def dispatch(self, venue, side, qty, price, ident, symbol="SPY"):
        return venue.dispatch(DispatchRequest(symbol, side, qty, D(price)),
                              client_order_id=ident)

    def seeded(self, qty=999):
        venue = PaperBrokerAdapter(starting_cash=D("100000"), fee_per_order=D("100"))
        self.assertTrue(self.dispatch(venue, "BUY", qty, "100", "seed").accepted)
        self.assertEqual(len(venue.advance({"SPY": D("100")}, at=AT)), 1)
        return venue

    def test_unfunded_fee_refusal_is_final_and_net_positive_exit_allowed(self):
        venue = self.seeded()
        before = venue.account_snapshot()
        self.assertEqual(before.cash, D(0))
        refused = self.dispatch(venue, "SELL", 1, "1", "unfunded")
        self.assertFalse(refused.accepted)
        self.assertEqual(refused.reason, "INSUFFICIENT_CASH")
        self.assertEqual(venue.account_snapshot(), before)
        self.assertEqual(venue.positions()[0].qty, 999)
        self.assertFalse(venue.open_orders())
        # A net-positive exit does not require spare cash.
        self.assertTrue(self.dispatch(venue, "SELL", 2, "100", "funded").accepted)
        self.assertEqual(len(venue.advance({"SPY": D("100")}, at=AT)), 1)
        self.assertEqual(venue.account_snapshot().cash, D(100))
        self.assertEqual(self.dispatch(venue, "SELL", 1, "1", "unfunded"), refused)
        self.assertTrue(self.dispatch(venue, "SELL", 1, "1", "new-key").accepted)
        self.assertEqual(len(venue.advance({"SPY": D("1")}, at=AT)), 1)
        snapshot = venue.account_snapshot()
        self.assertEqual((snapshot.cash, snapshot.reserved_cash, snapshot.available_cash),
                         (D(1), D(0), D(1)))
        self.assertEqual(venue.positions()[0].qty, 996)

    def test_sell_hold_protects_competing_buy_and_price_improvement(self):
        venue = self.seeded(997)
        buy = self.dispatch(venue, "BUY", 1, "20", "buy", "QQQ")
        self.assertTrue(buy.accepted)
        # $200 cash, $120 already held; $99 fee deficit cannot use that hold.
        denied = self.dispatch(venue, "SELL", 1, "1", "denied")
        self.assertFalse(denied.accepted)
        self.assertEqual(venue.account_snapshot().reserved_cash, D(120))
        self.assertEqual(venue.cancel(buy.broker_order_id).status, "CANCELLED")
        with localcontext() as ctx:
            ctx.prec = 3
            sell = self.dispatch(venue, "SELL", 1, "1", "sell")
        self.assertTrue(sell.accepted)
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                         (D(200), D(99), D(101)))
        buy2 = self.dispatch(venue, "BUY", 1, "1", "buy2", "QQQ")
        self.assertTrue(buy2.accepted)
        self.assertFalse(self.dispatch(venue, "SELL", 1, "1", "competing").accepted)
        # Price improvement releases unused fee hold, leaving the BUY hold.
        event, = venue.advance({"SPY": D("50")}, at=AT)
        self.assertEqual((event.price, event.fee), (D(50), D(100)))
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                         (D(150), D(101), D(49)))
        self.assertEqual(venue.positions()[0].qty, 996)

    def test_cancel_and_expiry_release_both_cash_and_shares_once(self):
        venue = self.seeded(997)
        sell = self.dispatch(venue, "SELL", 1, "1", "cancel-me")
        self.assertTrue(sell.accepted)
        self.assertEqual(venue.account_snapshot().reserved_cash, D(99))
        self.assertEqual(venue.cancel(sell.broker_order_id).status, "CANCELLED")
        self.assertEqual(venue.cancel(sell.broker_order_id).status, "CANCELLED")
        self.assertEqual(venue.account_snapshot().reserved_cash, D(0))
        sell2 = self.dispatch(venue, "SELL", 1, "1", "expire-me")
        self.assertTrue(sell2.accepted)
        self.assertEqual(venue.expire_session(at=AT), (sell2.broker_order_id,))
        self.assertEqual(venue.expire_session(at=AT), ())
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                         (D(200), D(0), D(200)))
        self.assertEqual(venue.positions()[0].qty, 997)
        self.assertTrue(self.dispatch(venue, "SELL", 997, "100", "all-shares").accepted)
