"""Abrupt process cuts of the scoped local lifecycle primitive, not runtime OMS.

Only synthetic persisted venue evidence is used. No adapter, cash settlement,
risk admission or live execution is exercised.
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    LIFECYCLE_TABLES, _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora.broker.base import FillEvent

AT = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def writer(db, venue):
    return _scoped_financial_write(
        db, {"venue": venue.snapshot}, {"venue": LIFECYCLE_TABLES})


def accept(tx, venue, side, client="client-a", event="accept-a"):
    return tx.apply(
        "venue", venue.accept, event_id=event, client_order_id=client,
        session_id="s1", policy_revision="r1", symbol="ABC", side=side,
        quantity=2, limit_price=D("50"), at=AT)


def finish(tx, venue, binding, side):
    fill = FillEvent("receipt-a", binding.broker_order_id, "client-a",
                     "ABC", side, 2, D("50"), D(".005"), AT)
    return tx.apply("venue", venue.terminate, binding, event_id="filled-a",
                    kind="FILLED", at=AT, fill=fill)


CHILD = """
import os
import runpy
import sys
m = runpy.run_path(sys.argv[1])
db = m["connect"](sys.argv[2])
venue = m["_LocalVenueLifecycle"](db)
with m["writer"](db, venue) as tx:
    binding = m["accept"](tx, venue, sys.argv[3])
    if m["finish"](tx, venue, binding, sys.argv[3]) is not True:
        raise AssertionError("expected new receipt")
    if sys.argv[4] == "before":
        os._exit(71)
os._exit(72)
"""


class LocalVenueLifecycleProcessCutsTests(unittest.TestCase):
    def exercise(self, mode, side, cut):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "venue.sqlite"
            with closing(connect(path)) as db:
                self.assertEqual(db.execute(
                    "PRAGMA journal_mode=" + mode).fetchone()[0].upper(), mode)
                db.execute("BEGIN IMMEDIATE")
                _install_local_venue_events(db)
                _install_local_venue_lifecycle(db)
                db.execute("COMMIT")
                venue = _LocalVenueLifecycle(db)
                with writer(db, venue) as tx:
                    initial = accept(tx, venue, side)
                before = venue.snapshot()
                self.assertEqual(len(before[0]), 1)
                self.assertEqual(before[1], ())
                self.assertEqual(len(before[2]), 1)

            proc = subprocess.run(
                [sys.executable, "-c", CHILD, str(Path(__file__).resolve()),
                 str(path), side, cut], capture_output=True, text=True,
                timeout=30)
            self.assertEqual(proc.returncode, 71 if cut == "before" else 72,
                             proc.stdout + proc.stderr)

            with closing(connect(path)) as db:
                venue = _LocalVenueLifecycle(db)
                recovered = venue.snapshot()
                if cut == "before":
                    self.assertEqual(recovered, before)
                else:
                    self.assertEqual(recovered[0], before[0])
                    self.assertEqual(recovered[2][0], before[2][0])
                    self.assertEqual(len(recovered[1]), 1)
                    self.assertEqual(len(recovered[2]), 2)
                    self.assertEqual(recovered[2][-1][3], "FILLED")
                with writer(db, venue) as tx:
                    binding = accept(tx, venue, side)
                    self.assertEqual(binding, initial)
                    self.assertIs(finish(tx, venue, binding, side),
                                  cut == "before")
                settled = venue.snapshot()
                self.assertEqual(len(settled[0]), 1)
                self.assertEqual(len(settled[1]), 1)
                self.assertEqual([row[0] for row in settled[2]], [1, 2])
                self.assertEqual(settled[2][-1][5], "receipt-a")
                if cut == "after":
                    self.assertEqual(settled, recovered)

            with closing(connect(path)) as db:
                venue = _LocalVenueLifecycle(db)
                self.assertEqual(venue.snapshot(), settled)
                with writer(db, venue) as tx:
                    self.assertFalse(finish(tx, venue, initial, side))
                self.assertEqual(venue.snapshot(), settled)
                with writer(db, venue) as tx:
                    next_order = accept(tx, venue, side, "client-b", "accept-b")
                self.assertEqual(next_order.broker_order_id, "paper-00000003")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_buy_receipt_process_cuts(self):
        for mode in ("DELETE", "WAL"):
            for cut in ("before", "after"):
                with self.subTest(mode=mode, cut=cut):
                    self.exercise(mode, "BUY", cut)

    def test_sell_receipt_process_cuts(self):
        for mode in ("DELETE", "WAL"):
            for cut in ("before", "after"):
                with self.subTest(mode=mode, cut=cut):
                    self.exercise(mode, "SELL", cut)


if __name__ == "__main__":
    unittest.main()
