"""Synthetic capacity-planning evidence; not an execution authorization."""
from itertools import product
import unittest

from alphora.broker.replay_capacity import plan_segment_capacity


def plan(n, held=(), orders=(), cap=256):
    return plan_segment_capacity(retained_events=n, event_capacity=cap,
                                 held_symbols=held, working_orders=orders)


class ReplayCapacityTests(unittest.TestCase):
    def test_last_slot_position_and_projected_buy_are_not_safe(self):
        self.assertTrue(plan(254).projected_discretionary_state_fits)
        # At 255, the admitted working BUY may fill and need two exit events.
        pending = plan(255, orders=(("BUY", "SPY"),))
        self.assertEqual((pending.terminal_slots, pending.liquidation_slots,
                          pending.uncommitted_slots), (1, 2, -2))
        self.assertFalse(pending.projected_discretionary_state_fits)
        filled = plan(256, held=("SPY",))
        self.assertEqual(filled.uncommitted_slots, -2)
        self.assertFalse(filled.projected_discretionary_state_fits)
        self.assertTrue(plan(253, orders=(("BUY", "SPY"),)).
                        projected_discretionary_state_fits)
        self.assertFalse(plan(254, orders=(("BUY", "SPY"),)).
                         projected_discretionary_state_fits)

    def test_multiple_orders_count_individually_and_symbols_once(self):
        budget = plan(10, ("SPY",), (("BUY", "SPY"), ("BUY", "QQQ"),
                                   ("BUY", "QQQ"), ("SELL", "SPY")), cap=18)
        self.assertEqual((budget.terminal_slots, budget.liquidation_slots,
                          budget.required_future_slots, budget.uncommitted_slots),
                         (4, 4, 8, 0))
        self.assertTrue(budget.projected_discretionary_state_fits)
        self.assertFalse(plan(11, ("SPY",), (("BUY", "SPY"), ("BUY", "QQQ"),
                                             ("BUY", "QQQ"), ("SELL", "SPY")),
                              cap=18).projected_discretionary_state_fits)

    def test_terminal_outcome_combinations_do_not_exceed_initial_plan(self):
        orders = (("BUY", "SPY"), ("BUY", "QQQ"), ("BUY", "QQQ"),
                  ("SELL", "IWM"))
        budget = plan(0, ("IWM",), orders)
        # Each working order may cancel or fill separately. Count a single
        # subsequent full exit attempt for every remaining long symbol.
        for outcomes in product((False, True), repeat=len(orders)):
            holdings = {"IWM": 1}
            for (side, symbol), fills in zip(orders, outcomes):
                if fills:
                    holdings[symbol] = holdings.get(symbol, 0) + (1 if side == "BUY" else -1)
            required = len(orders) + 2 * sum(qty > 0 for qty in holdings.values())
            self.assertLessEqual(required, budget.required_future_slots)

    def test_invalid_inputs_fail_closed(self):
        for n, held, orders, cap in (
            (True, (), (), 256), (-1, (), (), 256), (257, (), (), 256),
            (0, (), (), True), (0, (), (), 0), (0, (), (), 257),
            (0, ["SPY"], (), 256), (0, ("SPY", "SPY"), (), 256),
            (0, ("spy",), (), 256), (0, (), (("SELL", "SPY"),), 256),
            (0, (), (("SHORT", "SPY"),), 256),
            (0, (), (("BUY", []),), 256), (0, (), (("BUY",),), 256),
            (0, (), (("BUY", "SPY"),) * 257, 256),
        ):
            with self.subTest(n=n, held=held, orders=orders, cap=cap):
                with self.assertRaises(ValueError):
                    plan(n, held, orders, cap)
