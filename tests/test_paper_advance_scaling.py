"""Non-gating offline scaling observations for the combined atomic simulator.

Only financial invariants gate CI. Timings are descriptive and runner-specific;
fixture setup and memory tracing are excluded from latency samples. No broker,
real data, runtime authorization, or latency service-level claim.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from math import ceil
from statistics import median
from time import perf_counter_ns
import tracemalloc
import unittest

from alphora.broker.base import DispatchRequest
from alphora.broker.paper import PaperBrokerAdapter


T0 = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
T1 = T0 + timedelta(seconds=1)
MARKS = {"AAA": D(1), "BBB": D(1), "CCC": D(1)}
SAMPLES = 20


class AtomicAdvanceScalingTest(unittest.TestCase):
    def fixture(self, terminal_count, fill_count):
        venue = PaperBrokerAdapter()
        for i in range(terminal_count):
            ack = venue.dispatch(DispatchRequest("AAA", "BUY", 1, D(1)),
                                 client_order_id=f"history-{i}")
            self.assertTrue(ack.accepted)
        self.assertEqual(len(venue.advance(MARKS, at=T0)), terminal_count)
        ids = []
        for symbol in ("BBB", "CCC")[:fill_count]:
            ack = venue.dispatch(DispatchRequest(symbol, "BUY", 1, D(1)),
                                 client_order_id=f"new-{symbol}")
            self.assertTrue(ack.accepted)
            ids.append(ack.broker_order_id)
        return venue, tuple(ids)

    def verify(self, venue, events, count, ids):
        self.assertEqual(tuple(e.broker_order_id for e in events), ids)
        self.assertEqual(len({e.fill_id for e in events}), len(ids))
        snap = venue.account_snapshot()
        self.assertEqual((snap.equity, snap.cash, snap.reserved_cash),
                         (D(100000), D(100000 - count - len(ids)), D(0)))
        self.assertEqual(venue.open_orders(), ())
        for ident in ids:
            self.assertEqual(len(venue.fills(ident)), 1)

    def test_descriptive_atomic_advance_scaling(self):
        for count in (0, 100, 1000, 10000):
            for fill_count in (0, 2):
                with self.subTest(history=count, fills=fill_count):
                    original, ids = self.fixture(count, fill_count)
                    latencies = []
                    # Each sample begins with the same independent state.
                    for _ in range(SAMPLES):
                        venue = deepcopy(original)
                        start = perf_counter_ns()
                        events = venue.advance(MARKS, at=T1)
                        latencies.append(perf_counter_ns() - start)
                        self.verify(venue, events, count, ids)
                    # Allocation tracing is deliberately a separate sample.
                    venue = deepcopy(original)
                    tracemalloc.start()
                    try:
                        events = venue.advance(MARKS, at=T1)
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                    self.verify(venue, events, count, ids)
                    self.assertEqual(len(original.open_orders()), fill_count)
                    ordered = sorted(latencies)
                    print(f"ATOMIC_ADVANCE_BENCH history={count} fills={fill_count} "
                          f"samples={SAMPLES} median_ms={median(latencies)/1e6:.3f} "
                          f"p95_ms={ordered[ceil(.95*SAMPLES)-1]/1e6:.3f} "
                          f"peak_traced_bytes={peak}", flush=True)
