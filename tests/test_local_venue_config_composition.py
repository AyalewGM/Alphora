"""Composition regressions only; no runtime adapter or admission authority."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_config import (
    CONFIG_TABLES, _LocalVenueConfig, _LocalVenueConfiguration,
    _install_local_venue_config)
from alphora.broker._local_venue_events import _install_local_venue_events
from alphora.broker._local_venue_lifecycle import (
    LIFECYCLE_TABLES, _LocalVenueLifecycle, _install_local_venue_lifecycle)
from alphora.broker._local_venue_quarantine import (
    QUARANTINE_TABLES, _LocalVenueQuarantine, _install_local_venue_quarantine)


class LocalVenueConfigCompositionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "venue.sqlite"
        self.reopen()
        self.addCleanup(lambda: self.db.close())
        self.db.execute("BEGIN IMMEDIATE")
        _install_local_venue_events(self.db)
        _install_local_venue_lifecycle(self.db)
        _install_local_venue_quarantine(self.db)
        _install_local_venue_config(self.db)
        self.db.execute("COMMIT")
        self.config = _LocalVenueConfig("venue-test", D("100000"), D("37.25"), D(".01"))
        self.at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)

    def reopen(self):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.config_store = _LocalVenueConfiguration(self.db)
        self.lifecycle = _LocalVenueLifecycle(self.db)
        self.quarantine = _LocalVenueQuarantine(self.db, budget=(2, 64, 128))

    def writer(self):
        return _scoped_financial_write(
            self.db,
            {"config": self.config_store.snapshot, "lifecycle": self.lifecycle.snapshot,
             "quarantine": self.quarantine.snapshot},
            {"config": CONFIG_TABLES, "lifecycle": LIFECYCLE_TABLES,
             "quarantine": QUARANTINE_TABLES})

    def accept_fixture(self, tx, suffix="a"):
        return tx.apply("lifecycle", self.lifecycle.accept,
                        event_id="accept-" + suffix, client_order_id="client-" + suffix,
                        session_id="session-a", policy_revision="policy-a",
                        symbol="SPY", side="BUY", quantity=2,
                        limit_price=D("50"), at=self.at)

    def capture_fixture(self, tx, config):
        capture_id = tx.check(config.capture_id, operation_id="fixture-op", ordinal=0)
        return tx.apply("quarantine", self.quarantine.record,
                        capture_id=capture_id, captured_at=self.at,
                        envelope_format="fixture-v1", reason="UNVERIFIED",
                        payload=b"\x00\xfffixture")

    def test_genesis_lifecycle_capture_commit_and_cold_replay(self):
        with self.writer() as tx:
            self.assertTrue(tx.apply("config", self.config_store.bind, self.config))
            tx.check(self.config_store.require, self.config)
            first = self.accept_fixture(tx)
            self.assertTrue(self.capture_fixture(tx, self.config))
        expected = (self.config_store.snapshot(), self.lifecycle.snapshot(),
                    self.quarantine.snapshot())
        self.db.close()
        self.reopen()
        with self.writer() as tx:
            equivalent = replace(self.config, slippage_bps=D("37.2500"))
            self.assertFalse(tx.apply("config", self.config_store.bind, equivalent))
            tx.check(self.config_store.require, equivalent)
            self.assertEqual(self.accept_fixture(tx), first)
            self.assertFalse(self.capture_fixture(tx, equivalent))
        self.assertEqual((self.config_store.snapshot(), self.lifecycle.snapshot(),
                          self.quarantine.snapshot()), expected)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_caught_config_mismatch_rolls_back_other_provisional_writes(self):
        with self.writer() as tx:
            tx.apply("config", self.config_store.bind, self.config)
            self.accept_fixture(tx)
            self.capture_fixture(tx, self.config)
        expected = (self.config_store.snapshot(), self.lifecycle.snapshot(),
                    self.quarantine.snapshot())
        # Deliberately check late to verify transaction poison on a caught
        # failure, not to recommend late checks at runtime.
        with self.assertRaises(FinancialTransactionError):
            with self.writer() as tx:
                self.accept_fixture(tx, "b")
                try:
                    tx.check(self.config_store.require,
                             replace(self.config, fee_per_order=D(".02")))
                except ValueError as exc:
                    self.assertIn("UNVERIFIED", str(exc))
        self.db.close()
        self.reopen()
        self.assertEqual((self.config_store.snapshot(), self.lifecycle.snapshot(),
                          self.quarantine.snapshot()), expected)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
