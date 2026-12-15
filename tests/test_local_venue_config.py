"""Author regressions for the actual scoped configuration writer."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import (Decimal as D, Inexact, Rounded, Subnormal, Underflow,
                     ROUND_DOWN, localcontext)
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker.base import DispatchRequest
from alphora.broker.paper import PaperBrokerAdapter
from alphora.broker._local_venue_lifecycle import _install_local_venue_lifecycle
from alphora.broker._local_venue_quarantine import (
    _install_local_venue_quarantine, _LocalVenueQuarantine)
from alphora.broker._local_venue_config import (
    CONFIG_TABLES, _LocalVenueConfig, _LocalVenueConfiguration,
    _install_local_venue_config)


class LocalVenueConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "venue.sqlite"
        self.reopen()
        self.db.execute("BEGIN IMMEDIATE")
        _install_local_venue_events(self.db)
        _install_local_venue_lifecycle(self.db)
        _install_local_venue_quarantine(self.db)
        _install_local_venue_config(self.db)
        self.db.execute("COMMIT")
        self.config = _LocalVenueConfig("venue-a", D("100000"),
                                        D("37.25"), D("0.01"))

    def reopen(self):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.store = _LocalVenueConfiguration(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def writer(self):
        return _scoped_financial_write(self.db, {"config": self.store.snapshot},
                                       {"config": CONFIG_TABLES})

    def bind(self, config):
        with self.writer() as tx:
            return tx.apply("config", self.store.bind, config)

    def test_genesis_replay_reopen_and_conflicts(self):
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            self.store.require(self.config)
        self.assertTrue(self.bind(self.config))
        saved = self.store.snapshot()
        self.db.close()
        self.reopen()
        with localcontext() as ctx:
            ctx.prec = 3
            equivalent = replace(self.config, genesis_cash=D("100000.00"),
                                 slippage_bps=D("37.2500"))
            self.assertFalse(self.bind(equivalent))
            self.assertEqual(self.store.require(equivalent), self.config)
        for changed in (replace(self.config, venue_id="venue-b"),
                        replace(self.config, fee_per_order=D(".02")),
                        replace(self.config, genesis_cash=D("95000")),
                        replace(self.config, slippage_bps=D("38"))):
            with self.assertRaisesRegex(ValueError, "CONFLICT"):
                self.bind(changed)
            with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.store.require(changed)
        self.assertEqual(self.store.snapshot(), saved)

    def test_cold_reopen_canonical_config_is_context_independent(self):
        self.assertTrue(self.bind(self.config))
        saved = self.store.snapshot()
        capture = self.config.capture_id(operation_id="op-a", ordinal=0)
        equivalent = replace(self.config, genesis_cash=D("100000.00"),
                             slippage_bps=D("37.25" + "0" * 60),
                             fee_per_order=D("0.0100"))
        for precision in (3, 28, 80):
            for emin in (-2, -10):
                with self.subTest(precision=precision, emin=emin):
                    self.db.close()
                    self.reopen()
                    with localcontext() as ctx:
                        ctx.prec, ctx.Emin, ctx.Emax = precision, emin, 2
                        ctx.rounding, ctx.clamp = ROUND_DOWN, 1
                        for signal in (Rounded, Subnormal, Underflow, Inexact):
                            ctx.traps[signal] = True
                        self.assertFalse(self.bind(equivalent))
                        verified = self.store.require(equivalent)
                        self.assertEqual(verified.row(), saved[0])
                        self.assertEqual(verified.slippage_bps.as_tuple(),
                                         D("37.25").as_tuple())
                        self.assertEqual(verified.genesis_cash.as_tuple(),
                                         D("100000").as_tuple())
                        self.assertEqual(verified.fee_per_order.as_tuple(),
                                         D("0.01").as_tuple())
                        self.assertEqual(verified.capture_id(
                            operation_id="op-a", ordinal=0), capture)
                        with self.assertRaises(ValueError):
                            self.bind(replace(equivalent, slippage_bps=D("1e-60")))
                    self.assertEqual(self.store.snapshot(), saved)

    def test_verified_config_offline_adapter_context_parity(self):
        self.assertTrue(self.bind(self.config))
        equivalent = replace(self.config, slippage_bps=D("37.25" + "0" * 60))

        def exercise(expected):
            verified = self.store.require(expected)
            venue = PaperBrokerAdapter(starting_cash=verified.genesis_cash,
                                       slippage_bps=verified.slippage_bps,
                                       fee_per_order=verified.fee_per_order)
            at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
            ack = venue.dispatch(DispatchRequest("SPY", "BUY", 2, D("50")),
                                 client_order_id="buy-fixture")
            self.assertTrue(ack.accepted)
            fills = venue.advance({"SPY": D("49.70")}, at=at)
            self.assertEqual(len(fills), 1)
            self.assertEqual(fills[0].price, D("49.89"))
            self.assertEqual(venue.account_snapshot().cash, D("99900.21"))
            ack = venue.dispatch(DispatchRequest("SPY", "SELL", 1, D("49.80")),
                                 client_order_id="sell-fixture")
            self.assertTrue(ack.accepted)
            sales = venue.advance({"SPY": D("50.00")}, at=at)
            self.assertEqual(len(sales), 1)
            self.assertEqual(sales[0].price, D("49.81"))
            self.assertEqual(venue.account_snapshot().cash, D("99950.01"))
            return (fills, sales, venue.account_snapshot(), venue.positions())

        baseline = exercise(self.config)
        with localcontext() as ctx:
            ctx.prec, ctx.Emin, ctx.Emax = 3, -2, 2
            ctx.rounding, ctx.clamp = ROUND_DOWN, 1
            for signal in (Rounded, Subnormal, Underflow, Inexact):
                ctx.traps[signal] = True
            self.assertEqual(exercise(equivalent), baseline)

    def test_exact_settlement_overflow_discards_entire_staged_batch(self):
        # Legal 48-digit genesis. A sale profit would require 51 digits
        # including cents, outside the v1 exact context. Never round cash.
        genesis = D("9" * 48 + ".99")
        venue = PaperBrokerAdapter(starting_cash=genesis)
        at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        buy = venue.dispatch(DispatchRequest("SPY", "BUY", 1, D("1")),
                             client_order_id="seed-buy")
        self.assertTrue(buy.accepted)
        self.assertEqual(len(venue.advance({"SPY": D("1")}, at=at)), 1)
        sell = venue.dispatch(DispatchRequest("SPY", "SELL", 1, D("1")),
                              client_order_id="overflow-sale")
        self.assertTrue(sell.accepted)
        before = (venue.account_snapshot(), venue.positions(), venue.open_orders(),
                  venue.fills(sell.broker_order_id))
        with self.assertRaisesRegex(ValueError, "INEXACT_PAPER_SETTLEMENT"):
            venue.advance({"SPY": D("2")}, at=at)
        self.assertEqual((venue.account_snapshot(), venue.positions(), venue.open_orders(),
                          venue.fills(sell.broker_order_id)), before)
        # A supported price still settles exactly without losing the accepted intent.
        self.assertEqual(len(venue.advance({"SPY": D("1")}, at=at)), 1)
        self.assertEqual(venue.account_snapshot().cash, genesis)
        self.assertEqual(venue.account_snapshot().day_pnl, D("0"))

    def test_partial_cost_allocation_uses_single_half_even_rounding(self):
        from alphora.broker.paper import _allocated_cost
        for cost, qty, held, expected in (
            ("0.01", 1, 2, "0.00"), ("0.03", 1, 2, "0.02"),
            ("0.05", 1, 2, "0.02"), ("0.07", 1, 2, "0.04"),
            ("100.00", 1, 3, "33.33"),
        ):
            with self.subTest(cost=cost, qty=qty, held=held):
                with localcontext() as ctx:
                    ctx.prec = 3
                    ctx.traps[Inexact] = True
                    self.assertEqual(_allocated_cost(D(cost), qty, held), D(expected))

    def test_single_round_slippage_both_sides_and_limit_eligibility(self):
        at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        for mark, bps, buy, sell in (
            ("4.01", "12.468827930174563591022443890274314214463840399",
             "4.01", "4.01"),
            ("14.81", "77.650236326806212018906144496961512491559756921",
             "14.93", "14.69"),
        ):
            with self.subTest(mark=mark):
                from decimal import localcontext
                venue = PaperBrokerAdapter(slippage_bps=D(bps), fee_per_order=D(".01"))
                # At the previous falsely eligible BUY price, no fill.
                below = D(buy) - D(".01")
                a = venue.dispatch(DispatchRequest("AAA", "BUY", 1, below),
                                   client_order_id="below")
                self.assertTrue(a.accepted)
                self.assertEqual(venue.advance({"AAA": D(mark)}, at=at), ())
                venue.cancel(a.broker_order_id)
                a = venue.dispatch(DispatchRequest("AAA", "BUY", 1, D(buy)),
                                   client_order_id="buy")
                self.assertTrue(a.accepted)
                with localcontext() as ctx:
                    ctx.prec = 3
                    fills = venue.advance({"AAA": D(mark)}, at=at)
                self.assertEqual(tuple(f.price for f in fills), (D(buy),))
                self.assertEqual(venue.account_snapshot().cash, D("100000") - D(buy) - D(".01"))
                a = venue.dispatch(DispatchRequest("AAA", "SELL", 1, D(sell) + D(".01")),
                                   client_order_id="above")
                self.assertTrue(a.accepted)
                self.assertEqual(venue.advance({"AAA": D(mark)}, at=at), ())
                venue.cancel(a.broker_order_id)
                a = venue.dispatch(DispatchRequest("AAA", "SELL", 1, D(sell)),
                                   client_order_id="sell")
                self.assertTrue(a.accepted)
                self.assertEqual(tuple(f.price for f in venue.advance({"AAA": D(mark)}, at=at)),
                                 (D(sell),))
                self.assertEqual(venue.account_snapshot().cash,
                                 D("100000") - D(buy) + D(sell) - D(".02"))

    def test_fee_deficit_sell_reservation_and_both_matching_sequences(self):
        at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        for sell_first in (False, True):
            for price in ("0.01", "9.99", "10.00", "10.01"):
                with self.subTest(sell_first=sell_first, price=price):
                    venue = PaperBrokerAdapter(fee_per_order=D("10"))
                    seed = venue.dispatch(DispatchRequest("AAA", "BUY", 100, D("50")),
                                          client_order_id="seed")
                    self.assertTrue(seed.accepted)
                    venue.advance({"AAA": D("50")}, at=at)
                    deficit = max(D(0), D("10") - D(price))
                    buy_limit = D("94980") - deficit
                    requests = [
                        ("sale", DispatchRequest("AAA", "SELL", 1, D(price))),
                        ("buy", DispatchRequest("BBB", "BUY", 1, buy_limit)),
                    ]
                    if not sell_first:
                        requests.reverse()
                    for key, req in requests:
                        self.assertTrue(venue.dispatch(req, client_order_id=key).accepted)
                    self.assertEqual(venue.account_snapshot().available_cash, D(0))
                    fills = venue.advance({"AAA": D(price), "BBB": buy_limit}, at=at)
                    self.assertEqual(len(fills), 2)
                    snap = venue.account_snapshot()
                    self.assertEqual(snap.cash, max(D(0), D(price) - D("10")))
                    self.assertEqual(snap.reserved_cash, D(0))
                    self.assertEqual(snap.available_cash, snap.cash)

    def test_fee_deficit_rejects_unfunded_intent_and_releases_on_cancel(self):
        at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        venue = PaperBrokerAdapter(fee_per_order=D("10"))
        venue.dispatch(DispatchRequest("AAA", "BUY", 100, D("50")),
                       client_order_id="seed")
        venue.advance({"AAA": D("50")}, at=at)
        full = venue.dispatch(DispatchRequest("BBB", "BUY", 1, D("94980")),
                              client_order_id="full")
        sale = DispatchRequest("AAA", "SELL", 1, D(".01"))
        before = venue.account_snapshot()
        self.assertFalse(venue.dispatch(sale, client_order_id="sale").accepted)
        self.assertEqual(venue.account_snapshot(), before)
        venue.cancel(full.broker_order_id)
        accepted = venue.dispatch(sale, client_order_id="sale")
        self.assertTrue(accepted.accepted)
        self.assertEqual(venue.account_snapshot().reserved_cash, D("9.99"))
        self.assertTrue(venue.dispatch(sale, client_order_id="sale").accepted)
        self.assertEqual(venue.account_snapshot().reserved_cash, D("9.99"))
        venue.cancel(accepted.broker_order_id)
        self.assertEqual(venue.account_snapshot().reserved_cash, D(0))
        accepted = venue.dispatch(sale, client_order_id="expire")
        self.assertTrue(accepted.accepted)
        venue.expire_session(at=at)
        self.assertEqual(venue.account_snapshot().reserved_cash, D(0))

    def test_failed_transaction_and_invalid_config(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.writer() as tx:
                tx.apply("config", self.store.bind, self.config)
                raise RuntimeError("abort")
        self.assertEqual(self.store.snapshot(), ())
        for changed in (replace(self.config, fee_per_order=D(".005")),
                        replace(self.config, genesis_cash=D("0")),
                        replace(self.config, slippage_bps=D("10000")),
                        replace(self.config, slippage_bps=D("1e-60")),
                        replace(self.config, fee_per_order=D("NaN"))):
            with self.assertRaises(ValueError):
                self.bind(changed)
        self.assertEqual(self.store.snapshot(), ())

    def test_existing_quarantine_blocks_genesis(self):
        self.db.execute("BEGIN IMMEDIATE")
        _LocalVenueQuarantine(self.db).record(
            capture_id="prior", captured_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
            envelope_format="raw-v1", reason="UNVERIFIED", payload=b"prior")
        self.db.execute("COMMIT")
        with self.assertRaisesRegex(ValueError, "LEGACY_EVIDENCE"):
            self.bind(self.config)
        self.assertEqual(self.store.snapshot(), ())

    def test_capture_identity_and_noncanonical_persisted_config(self):
        a = self.config.capture_id(operation_id="op-a", ordinal=0)
        self.assertEqual(a, replace(self.config, slippage_bps=D("37.250"))
                         .capture_id(operation_id="op-a", ordinal=0))
        self.assertNotEqual(a, self.config.capture_id(operation_id="op-a", ordinal=1))
        self.assertNotEqual(a, self.config.capture_id(operation_id="op-b", ordinal=0))
        self.assertNotEqual(a, replace(self.config, venue_id="other")
                            .capture_id(operation_id="op-a", ordinal=0))
        with self.assertRaises(ValueError):
            self.config.capture_id(operation_id="op-a", ordinal=True)
        self.bind(self.config)
        self.db.execute("UPDATE local_venue_config_v1 SET genesis_cash='100000.00'")
        with self.assertRaisesRegex(ValueError, "INVALID_LOCAL_VENUE_CONFIG"):
            self.store.require(self.config)


if __name__ == "__main__":
    unittest.main()
