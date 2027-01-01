"""Actual component fresh-store initialization, no operational manager."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_genesis import _create_financial_store
from alphora.broker._local_venue_config import (
    _LocalVenueConfig, _LocalVenueConfiguration,
)
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations


SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D("100000"), D("0"), D("1"))


class FinancialGenesisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "financial.db"

    def create(self):
        _create_financial_store(self.path, session_id=SESSION, venue_config=CONFIG)

    def assert_empty_claim(self, path):
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute(
                "SELECT name FROM sqlite_master").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
        with self.assertRaises(FileExistsError):
            _create_financial_store(path, session_id=SESSION, venue_config=CONFIG)

    def test_actual_book_ledger_venue_genesis_and_existing_rejection(self):
        self.create()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"book_meta", "buy_intents", "hypothetical_fills",
                             "hypothetical_sells", "reconciliation_guard",
                             "ledger_meta", "orders", "order_events", "order_fills",
                             "local_venue_order_v1", "local_venue_fill_v1",
                             "local_venue_lifecycle_v1", "local_venue_quarantine_v1",
                             "local_venue_config_v1"}.issubset(tables))
            self.assertEqual(_LocalVenueConfiguration(db).require(CONFIG), CONFIG)
            before = tuple(db.iterdump())
        with self.assertRaises(FileExistsError):
            self.create()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tuple(db.iterdump()), before)
        book = OfflineReservations(self.path, session_id=SESSION, storage_mode="reopen")
        self.addCleanup(book.close)
        ledger = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(ledger.close)
        self.assertEqual(book.snapshot().cash, D("100000"))
        self.assertFalse(book.snapshot().halted)
        self.assertEqual(ledger.session_id, SESSION)

    def test_failure_after_book_or_ledger_rolls_back_all_schema(self):
        for target in ("alphora.orders.OrderLedger._initialize_locked",
                       "alphora._financial_genesis._install_local_venue_config"):
            with self.subTest(target=target):
                path = Path(self.tmp.name) / (target.rsplit(".", 1)[-1] + ".db")
                with patch(target, side_effect=RuntimeError("injected")):
                    with self.assertRaisesRegex(RuntimeError, "injected"):
                        _create_financial_store(path, session_id=SESSION,
                                                venue_config=CONFIG)
                self.assert_empty_claim(path)

    def test_process_death_after_actual_book_and_ledger_leaves_no_clear_book(self):
        script = """
import os
import sys
from decimal import Decimal as D
from unittest.mock import patch
from alphora._financial_genesis import _create_financial_store
from alphora.broker._local_venue_config import _LocalVenueConfig
with patch('alphora._financial_genesis._install_local_venue_events',
           side_effect=lambda db: os._exit(71)):
    _create_financial_store(sys.argv[1], session_id='2026-12-16',
        venue_config=_LocalVenueConfig('fixture-venue', D('100000'), D(0), D(1)))
"""
        p = subprocess.run([sys.executable, "-c", script, str(self.path)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 71, p.stdout + p.stderr)
        self.assert_empty_claim(self.path)

    def test_invalid_config_does_not_claim_path(self):
        wrong = _LocalVenueConfig("fixture-venue", D("99999"), D(0), D(1))
        with self.assertRaisesRegex(ValueError, "INVALID_FINANCIAL_GENESIS"):
            _create_financial_store(self.path, session_id=SESSION, venue_config=wrong)
        self.assertFalse(self.path.exists())
