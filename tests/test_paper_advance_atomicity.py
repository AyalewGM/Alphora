"""Direct offline venue: a rejected batch must have no observable effects."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import unittest
from unittest.mock import patch

from alphora.broker.base import DispatchRequest, FillEvent
from alphora.broker.paper import PaperBrokerAdapter


T0 = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
T1 = T0 + timedelta(seconds=1)


class PaperAdvanceAtomicityTest(unittest.TestCase):
    def dispatch(self, venue, symbol, side, qty, limit, client):
        ack = venue.dispatch(DispatchRequest(symbol, side, qty, D(limit)),
                             client_order_id=client)
        self.assertTrue(ack.accepted)
        return ack.broker_order_id

    def state(self, venue, ids):
        return (venue.account_snapshot(), venue.positions(), venue.open_orders(),
                tuple(venue.order_status(i) for i in ids),
                tuple(venue.fills(i) for i in ids))

    def test_late_adjusted_price_failure_leaves_all_state_unchanged(self):
        venue = PaperBrokerAdapter(slippage_bps=D(100), fee_per_order=D(1))
        seed = self.dispatch(venue, "SPY", "BUY", 1, "110", "seed")
        venue.advance({"SPY": D(100)}, at=T0)
        a = self.dispatch(venue, "AAA", "BUY", 1, "110", "a")
        b = self.dispatch(venue, "BBB", "BUY", 1, "110", "b")
        before = self.state(venue, (seed, a, b))
        self.assertEqual(before[0].reserved_cash, D(222))
        # The second mark is cent-quantizable before the 1% BUY adjustment,
        # but not after it. The first order would already have filled.
        with self.assertRaisesRegex(ValueError, "INVALID_MONEY"):
            venue.advance({"SPY": D(90), "AAA": D(100),
                           "BBB": D("9.99e47")}, at=T1)
        self.assertEqual(self.state(venue, (seed, a, b)), before)
        self.assertEqual(venue.require_fresh_mark("SPY", at=T1), D(100))
        with self.assertRaisesRegex(ValueError, "UNVERIFIED_OR_STALE_MARK"):
            venue.require_fresh_mark("AAA", at=T1)

        marks = {"SPY": D(100), "AAA": D(100), "BBB": D(100)}
        events = venue.advance(marks, at=T1)
        self.assertEqual(tuple(e.broker_order_id for e in events), (a, b))
        self.assertEqual(tuple(e.price for e in events), (D(101), D(101)))
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.equity),
                         (D(99694), D(0), D(99994)))
        self.assertEqual(venue.advance(marks, at=T1), ())
        self.assertEqual(tuple(len(venue.fills(i)) for i in (seed, a, b)),
                         (1, 1, 1))

    def test_receipt_failure_rolls_back_buy_and_sell_with_bounded_marks(self):
        venue = PaperBrokerAdapter(fee_per_order=D(1))
        seed = self.dispatch(venue, "SPY", "BUY", 2, "100", "seed")
        venue.advance({"SPY": D(100)}, at=T0)
        sell = self.dispatch(venue, "SPY", "SELL", 1, "100", "sell")
        buy = self.dispatch(venue, "QQQ", "BUY", 1, "100", "buy")
        before = self.state(venue, (seed, sell, buy))
        marks = {"SPY": D(100), "QQQ": D(100)}
        # Inject a failure at construction of the second receipt, after its
        # accounting operations, while allowing the first receipt to exist.
        def receipt(*args):
            if args[1] == buy:
                raise ValueError("INJECTED_RECEIPT_FAILURE")
            return FillEvent(*args)

        with patch("alphora.broker.paper.FillEvent", side_effect=receipt):
            with self.assertRaisesRegex(ValueError, "INJECTED_RECEIPT_FAILURE"):
                venue.advance(marks, at=T1)
        self.assertEqual(self.state(venue, (seed, sell, buy)), before)
        self.assertEqual(venue.require_fresh_mark("SPY", at=T1), D(100))
        with self.assertRaisesRegex(ValueError, "UNVERIFIED_OR_STALE_MARK"):
            venue.require_fresh_mark("QQQ", at=T1)
        # Both share and cash reservations must still be held: a competing
        # SELL for both original shares cannot be accepted.
        self.assertFalse(venue.dispatch(
            DispatchRequest("SPY", "SELL", 2, D(100)),
            client_order_id="competing").accepted)
        events = venue.advance(marks, at=T1)
        self.assertEqual(tuple(e.broker_order_id for e in events), (sell, buy))
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.equity),
                         (D(99797), D(0), D(99997)))
        self.assertEqual(venue.advance(marks, at=T1), ())
        self.assertEqual(tuple(len(venue.fills(i)) for i in (seed, sell, buy)),
                         (1, 1, 1))

    def test_fee_shortfall_sell_and_buy_batch_is_atomic(self):
        # #119 + #122 interaction: SELL can consume reserved cash as well
        # as shares; the second receipt failure must roll back both holds.
        venue = PaperBrokerAdapter(starting_cash=D("100000"),
                                   fee_per_order=D("100"))
        seed = self.dispatch(venue, "SPY", "BUY", 997, "100", "seed")
        venue.advance({"SPY": D(100)}, at=T0)
        sell = self.dispatch(venue, "SPY", "SELL", 1, "1", "sell")
        buy = self.dispatch(venue, "QQQ", "BUY", 1, "1", "buy")
        before = self.state(venue, (seed, sell, buy))
        self.assertEqual((before[0].cash, before[0].reserved_cash,
                          before[0].available_cash), (D(200), D(200), D(0)))
        marks = {"SPY": D(50), "QQQ": D(1)}

        def receipt(*args):
            if args[1] == buy:
                raise ValueError("INJECTED_SECOND_RECEIPT_FAILURE")
            return FillEvent(*args)

        with patch("alphora.broker.paper.FillEvent", side_effect=receipt):
            with self.assertRaisesRegex(ValueError, "INJECTED_SECOND_RECEIPT_FAILURE"):
                venue.advance(marks, at=T1)
        self.assertEqual(self.state(venue, (seed, sell, buy)), before)
        self.assertEqual(venue.require_fresh_mark("SPY", at=T1), D(100))
        with self.assertRaisesRegex(ValueError, "UNVERIFIED_OR_STALE_MARK"):
            venue.require_fresh_mark("QQQ", at=T1)

        events = venue.advance(marks, at=T1)
        self.assertEqual(tuple(e.broker_order_id for e in events), (sell, buy))
        self.assertEqual(tuple((e.price, e.fee) for e in events),
                         ((D(50), D(100)), (D(1), D(100))))
        snap = venue.account_snapshot()
        self.assertEqual((snap.cash, snap.reserved_cash, snap.available_cash),
                         (D(49), D(0), D(49)))
        self.assertEqual({p.symbol: p.qty for p in venue.positions()},
                         {"SPY": 996, "QQQ": 1})
        self.assertEqual(venue.advance(marks, at=T1), ())
        self.assertEqual(tuple(len(venue.fills(i)) for i in (seed, sell, buy)),
                         (1, 1, 1))
