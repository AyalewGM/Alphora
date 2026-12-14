"""Author regressions for the actual scoped configuration writer."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_events import _install_local_venue_events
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
