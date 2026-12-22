"""Synthetic transaction-owned capacity persistence; not operational admission."""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_capacity_reservation import (
    _CAPACITY_DDL, _capacity_history_locked, _capacity_request_digest,
    _append_capacity_reservation_locked, _require_reserved_capacity_locked,
)
from alphora._financial_operation_receipt import _RECEIPT_DDL, _append_receipt_locked, _receipt_history_locked
from alphora._financial_preflight import _catalog, _financial_state_evidence_locked
from alphora._scoped_financial_transaction import _scoped_financial_write

IDENTITY = dict(portfolio="portfolio", authority="authority", epoch="epoch")
LIMIT = "alphora._financial_preflight._COMMITMENT_MAX_ROWS"


def snapshot(db, catalog):
    db.execute("BEGIN")
    try:
        return (_financial_state_evidence_locked(db, catalog),
                _receipt_history_locked(db, catalog),
                _capacity_history_locked(db, catalog))
    finally:
        db.execute("ROLLBACK")


def admit(db, catalog, revision, prior, order, *, shares=2,
          attempt=None, fail=False, wrong_pin=False):
    reservation = dict(revision=revision, session="session", policy="policy",
                       order=order, attempt=attempt or order+"-attempt", shares=shares,
                       other_receipts=1, other_rows=0, other_bytes=0,
                       max_cell=128, admission_digest="a"*64)
    operation = "operation-"+str(revision)
    request = _capacity_request_digest(
        **IDENTITY, prior=prior, operation=operation, **reservation)
    reads = dict(receipts=lambda: _receipt_history_locked(db, catalog),
                 capacity=lambda: _capacity_history_locked(db, catalog))
    tables = dict(receipts=("financial_operation_receipts_v1",),
                  capacity=("financial_capacity_reservations_v1",))
    with _scoped_financial_write(db, reads, tables) as tx:
        # Check the authenticated predecessor before provisional DML.
        tx.check(lambda: _verify_prior(db, catalog, prior))
        tx.apply("receipts", partial(_append_receipt_locked, db, catalog,
                 **IDENTITY, revision=revision, prior=prior, operation=operation,
                 request_digest=request))
        tx.apply("capacity", _append_capacity_reservation_locked, db, catalog,
                 trusted_request_digest="0"*64 if wrong_pin else request,
                 **reservation)
        tx.require_at_commit(_require_reserved_capacity_locked, db, catalog)
        if fail:
            raise RuntimeError("interrupted admission")


def _verify_prior(db, catalog, prior):
    if _financial_state_evidence_locked(db, catalog)[0] != prior:
        raise ValueError("stale predecessor")


class DurableCapacityReservationTests(unittest.TestCase):
    def test_cold_headroom_and_atomic_failure_in_both_journals(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode="+journal)
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_DDL)
                    db.execute(_CAPACITY_DDL)
                    catalog = _catalog(db)
                    genesis = snapshot(db, catalog)
                    # One actual receipt + one reservation + three reserved
                    # successor receipts (two shares and one safety receipt).
                    with patch(LIMIT, 4), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        admit(db, catalog, 0, genesis[0][0], "first")
                    self.assertEqual(snapshot(db, catalog), genesis)
                    with patch(LIMIT, 5):
                        admit(db, catalog, 0, genesis[0][0], "first")
                    committed = snapshot(db, catalog)
                    self.assertEqual(len(committed[1]), 1)
                    self.assertEqual(len(committed[2]), 1)
                    self.assertEqual(committed[2][0][5:7], (2, 1))
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(snapshot(db, catalog), committed)
                    # A second writer must see the first writer's durable
                    # reservation, even after closing and reopening.
                    # Actual rows 4 + reserved receipts 6 = 10, not 7.
                    with patch(LIMIT, 9), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        admit(db, catalog, 1, committed[0][0], "second")
                    self.assertEqual(snapshot(db, catalog), committed)
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        admit(db, catalog, 1, committed[0][0], "second", fail=True)
                    self.assertEqual(snapshot(db, catalog), committed)
                    with patch(LIMIT, 10):
                        admit(db, catalog, 1, committed[0][0], "second")
                    second = snapshot(db, catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(snapshot(db, catalog), second)
                    self.assertEqual((len(second[1]), len(second[2])), (2, 2))

    def test_conflicting_pins_duplicates_and_mutations_reject(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute(_RECEIPT_DDL)
            db.execute(_CAPACITY_DDL)
            catalog = _catalog(db)
            genesis = snapshot(db, catalog)
            with self.assertRaisesRegex(ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                admit(db, catalog, 0, genesis[0][0], "first", wrong_pin=True)
            self.assertEqual(snapshot(db, catalog), genesis)
            admit(db, catalog, 0, genesis[0][0], "first")
            first = snapshot(db, catalog)
            for order, attempt in (("first", None), ("second", "first-attempt")):
                with self.subTest(order=order, attempt=attempt), self.assertRaises(ValueError):
                    admit(db, catalog, 1, first[0][0], order, attempt=attempt)
                self.assertEqual(snapshot(db, catalog), first)
            with self.assertRaisesRegex(ValueError, "stale predecessor"):
                admit(db, catalog, 1, genesis[0][0], "second")
            self.assertEqual(snapshot(db, catalog), first)
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE financial_capacity_reservations_v1 SET shares=1")
                with self.assertRaisesRegex(ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                    _capacity_history_locked(db, catalog)
            finally:
                db.execute("ROLLBACK")
            self.assertEqual(snapshot(db, catalog), first)
