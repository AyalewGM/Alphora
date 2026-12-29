"""Synthetic transaction-owned capacity persistence; not operational admission."""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_capacity_reservation import (
    _CAPACITY_DDL, _capacity_history_locked, _capacity_request_digest,
    _append_capacity_reservation_locked,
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
          attempt=None, fail=False, wrong_pin=False, crash=False):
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
    # Synthetic owner fixture: derive pins from a previously observed snapshot.
    # Operational pins must instead originate in independently authenticated
    # operation classification; the transaction never derives its own pins.
    observed = snapshot(db, catalog)
    if observed[0][0] != prior:
        raise ValueError("stale predecessor")
    before = tuple((row[0], observed[1][row[0]-1][6]) for row in observed[2])
    after = before + ((revision+1, request),)
    with _scoped_financial_write(db, reads, tables,
                                 capacity_catalog=catalog,
                                 capacity_admission_pins=(before, after)) as tx:
        # Check the authenticated predecessor before provisional DML.
        tx.check(lambda: _verify_prior(db, catalog, prior))
        tx.apply("receipts", partial(_append_receipt_locked, db, catalog,
                 **IDENTITY, revision=revision, prior=prior, operation=operation,
                 request_digest=request))
        tx.apply("capacity", _append_capacity_reservation_locked, db, catalog,
                 trusted_request_digest="0"*64 if wrong_pin else request,
                 **reservation)
        # Capacity finalization is mandatory at the scoped owner; no caller hook.
        if crash:
            os._exit(73)  # no context-manager or connection cleanup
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

    def test_encoded_capacity_boundary_counts_receipt_framing_and_digit_growth(self):
        # Eight potential effects plus one safety receipt: the successor
        # count crosses from 1 to 10. Measure the actual committed fixture
        # separately, then derive the future encoded budget from the wire
        # domain rather than calling the envelope projection under test.
        from alphora._financial_preflight import _commitment_row

        with closing(sqlite3.connect(":memory:", isolation_level=None)) as ref:
            ref.execute(_RECEIPT_DDL)
            ref.execute(_CAPACITY_DDL)
            reference_catalog = _catalog(ref)
            reference_genesis = snapshot(ref, reference_catalog)
            admit(ref, reference_catalog, 0, reference_genesis[0][0],
                  "first", shares=8)
            reference_committed = snapshot(ref, reference_catalog)
        worst_row = (10, "p"*128, "a"*128, "e"*128, "o"*128,
                     "0"*64, "f"*64)
        budget = (reference_committed[0][2]
                  + 9 * (8 + len(_commitment_row(worst_row))) + 1)
        limit = "alphora._financial_preflight._COMMITMENT_MAX_ENCODED_BYTES"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode="+journal)
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_DDL)
                    db.execute(_CAPACITY_DDL)
                    catalog = _catalog(db)
                    self.assertEqual(catalog, reference_catalog)
                    genesis = snapshot(db, catalog)
                    self.assertEqual(genesis, reference_genesis)
                    with patch(limit, budget-1), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        admit(db, catalog, 0, genesis[0][0], "first", shares=8)
                    self.assertEqual(snapshot(db, catalog), genesis)
                    with patch(limit, budget):
                        admit(db, catalog, 0, genesis[0][0], "first", shares=8)
                    self.assertEqual(snapshot(db, catalog), reference_committed)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(snapshot(db, catalog), reference_committed)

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

    def test_capacity_catalog_cannot_opt_out_and_receipt_growth_is_checked(self):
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
                    with patch(LIMIT, 5):
                        admit(db, catalog, 0, genesis[0][0], "first")
                    first = snapshot(db, catalog)
                    reads = dict(receipts=lambda: _receipt_history_locked(db, catalog))
                    tables = dict(receipts=("financial_operation_receipts_v1",))
                    for pin in (None, ()):
                        with self.assertRaisesRegex(
                                ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                            with _scoped_financial_write(
                                    db, reads, tables, capacity_catalog=pin):
                                self.fail("unverified capacity owner entered")
                        self.assertEqual(snapshot(db, catalog), first)

                    def additional_receipt():
                        # No capacity component or explicit final hook. Existing
                        # reserved headroom must still be protected.
                        with _scoped_financial_write(
                                db, reads, tables, capacity_catalog=catalog,
                                capacity_admission_pins=(
                                    ((1, first[1][0][6]),),
                                    ((1, first[1][0][6]),))) as tx:
                            tx.apply("receipts", partial(
                                _append_receipt_locked, db, catalog, **IDENTITY,
                                revision=1, prior=first[0][0], operation="extra",
                                request_digest="b"*64))

                    with patch(LIMIT, 5), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        additional_receipt()
                    self.assertEqual(snapshot(db, catalog), first)
                    with patch(LIMIT, 6):
                        additional_receipt()
                    second = snapshot(db, catalog)
                    self.assertEqual(len(second[1]), 2)
                    self.assertEqual(second[2], first[2])
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(snapshot(db, catalog), second)

    def test_classified_admission_requires_exact_reservation_at_commit(self):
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
                    prior = genesis[0][0]
                    reservation = dict(revision=0, session="session", policy="policy",
                                       order="first", attempt="first-attempt", shares=2,
                                       other_receipts=1, other_rows=0, other_bytes=0,
                                       max_cell=128, admission_digest="a"*64)
                    request = _capacity_request_digest(
                        **IDENTITY, prior=prior, operation="operation-0", **reservation)
                    reads = dict(receipts=lambda: _receipt_history_locked(db, catalog))
                    tables = dict(receipts=("financial_operation_receipts_v1",))
                    # The synthetic independent classification says this receipt
                    # is an admission. Ample free capacity cannot replace enrollment.
                    with self.assertRaisesRegex(ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                        with _scoped_financial_write(
                                db, reads, tables, capacity_catalog=catalog,
                                capacity_admission_pins=((), ((1, request),))) as tx:
                            tx.apply("receipts", partial(
                                _append_receipt_locked, db, catalog, **IDENTITY,
                                revision=0, prior=prior, operation="operation-0",
                                request_digest=request))
                    self.assertEqual(snapshot(db, catalog), genesis)
                    with self.assertRaisesRegex(ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                        with _scoped_financial_write(db, reads, tables,
                                                     capacity_catalog=catalog):
                            self.fail("missing classification admitted")
                    admit(db, catalog, 0, prior, "first")
                    first = snapshot(db, catalog)
                    with self.assertRaisesRegex(ValueError, "CAPACITY_RESERVATION_UNVERIFIED"):
                        with _scoped_financial_write(
                                db, reads, tables, capacity_catalog=catalog,
                                capacity_admission_pins=((), ())):
                            self.fail("existing admission classification omitted")
                    self.assertEqual(snapshot(db, catalog), first)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(snapshot(db, catalog), first)

    def test_settlement_coverage_binds_original_reservation_quantities(self):
        from alphora._financial_capacity_reservation import (
            _require_settlement_reservation_coverage_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = ((1, "accepted", "first", "first-attempt", "ACCEPTED",
                   None, "a"*64),
                  (2, "filled", "first", "first-attempt", "FILLED",
                   "fill-1", "b"*64))
        prospective = (("second", "second-attempt", 3),)
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode="+journal)
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_DDL)
                    db.execute(_CAPACITY_DDL)
                    catalog = _catalog(db)
                    initial = snapshot(db, catalog)
                    admit(db, catalog, 0, initial[0][0], "first")
                    first = snapshot(db, catalog)
                    admit(db, catalog, 1, first[0][0], "second", shares=3)
                    committed = snapshot(db, catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    def coverage(history=source, quantities=(2, 2),
                                 pending=prospective, owner=scope,
                                 prior=committed[0][0], revision=2,
                                 wrong_pin=False):
                        pin, _ = _project_source(scope=owner, source=history)
                        args = dict(scope=owner, revision=revision, prior=prior,
                                    source=history, trusted_source_digest=pin,
                                    quantities=quantities, prospective=pending)
                        witness, _ = _quantity_capacity_evidence(**args)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            return _require_settlement_reservation_coverage_locked(
                                db, catalog, **args,
                                trusted_capacity_digest="0"*64 if wrong_pin else witness)
                        finally:
                            db.execute("ROLLBACK")

                    # The first order is terminal, but it remains enrolled;
                    # no headroom is released even after this check succeeds.
                    self.assertEqual(coverage(), (4, 3))
                    for changes in (
                            dict(pending=()),
                            dict(pending=(("second", "second-attempt", 2),)),
                            dict(pending=(("second", "first-attempt", 3),)),
                            dict(pending=(("second", "second-attempt", 3),
                                          ("third", "third-attempt", 1))),
                            dict(history=(), quantities=()),
                            dict(quantities=(3, 3)),
                            dict(owner=scope[:-1]+("other-policy",)),
                            dict(owner=("other-portfolio",)+scope[1:]),
                            dict(prior=first[0][0]),
                            dict(revision=1),
                            dict(wrong_pin=True)):
                        with self.subTest(changes=changes), self.assertRaises(ValueError):
                            coverage(**changes)
                    self.assertEqual(snapshot(db, catalog), committed)

    def test_reserved_multi_order_successor_binds_exact_source_prefix(self):
        from alphora._financial_capacity_reservation import (
            _require_reserved_settlement_successor_locked,
            _reserved_settlement_successor_digest,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        scope = ("portfolio", "authority", "epoch", "session", "policy")
        first = ((1, "accept-a", "first", "first-attempt", "ACCEPTED",
                  None, "a"*64),
                 (2, "partial-a", "first", "first-attempt", "PARTIAL_FILL",
                  "fill-a1", "b"*64))
        final = first + (
            (3, "fill-a", "first", "first-attempt", "FILLED", "fill-a2", "c"*64),
            (4, "accept-b", "second", "second-attempt", "ACCEPTED", None, "d"*64),
            (5, "fill-b", "second", "second-attempt", "FILLED", "fill-b1", "e"*64))
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode="+journal)
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_DDL)
                    db.execute(_CAPACITY_DDL)
                    catalog = _catalog(db)
                    admit(db, catalog, 0, snapshot(db, catalog)[0][0], "first")
                    admit(db, catalog, 1, snapshot(db, catalog)[0][0], "second", shares=3)
                    committed = snapshot(db, catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    prior = committed[0][0]
                    pins = tuple((row[0], committed[1][row[0]-1][6])
                                 for row in committed[2])

                    def witness(source, quantities, pending):
                        source_pin, _ = _project_source(scope=scope, source=source)
                        cap_pin, _ = _quantity_capacity_evidence(
                            scope=scope, revision=2, prior=prior, source=source,
                            trusted_source_digest=source_pin, quantities=quantities,
                            prospective=pending)
                        return source, quantities, pending, source_pin, cap_pin

                    before = witness(first, (2, 1), (("second", "second-attempt", 3),))
                    after = witness(final, (2, 1, 1, 3, 3), ())
                    args = dict(scope=scope, revision=2, prior=prior,
                                admission_pins=pins, predecessor=before, successor=after)
                    trusted = _reserved_settlement_successor_digest(**args)

                    def check(pin=trusted, **changes):
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            return _require_reserved_settlement_successor_locked(
                                db, catalog, trusted_request_digest=pin,
                                **dict(args, **changes))
                        finally:
                            db.execute("ROLLBACK")

                    self.assertEqual(check(), (((5, 4), (0, 0)), committed[2]))
                    # A fresh self-consistent hash cannot repair changed history.
                    changed = (final[0][:-1]+("f"*64,),) + final[1:]
                    rewritten = witness(changed, (2, 1, 1, 3, 3), ())
                    with self.assertRaises(ValueError):
                        _reserved_settlement_successor_digest(
                            **dict(args, successor=rewritten))
                    # Valid source and quantity evidence, but a foreign order has
                    # no durable reservation even if the request is re-pinned.
                    foreign = final[:3] + (
                        (4, "accept-c", "third", "third-attempt", "ACCEPTED", None, "d"*64),
                        (5, "fill-c", "third", "third-attempt", "FILLED", "fill-c1", "e"*64))
                    wrong = witness(foreign, (2, 1, 1, 3, 3), ())
                    wrong_pin = _reserved_settlement_successor_digest(
                        **dict(args, successor=wrong))
                    with self.assertRaises(ValueError):
                        check(wrong_pin, successor=wrong)
                    with self.assertRaises(ValueError):
                        check("0"*64)
                    incomplete = pins[:1]
                    incomplete_pin = _reserved_settlement_successor_digest(
                        **dict(args, admission_pins=incomplete))
                    with self.assertRaises(ValueError):
                        check(incomplete_pin, admission_pins=incomplete)
                    # Reopen verification has made no writes or capacity releases.
                    self.assertEqual(snapshot(db, catalog), committed)

    def test_interleaved_reserved_venue_source_matches_typed_successor(self):
        """Synthetic persisted venue + capacity evidence, not runtime posting."""
        from datetime import datetime, timedelta, timezone
        from decimal import Decimal as D
        from alphora._financial_capacity_reservation import (
            _require_reserved_settlement_successor_locked,
            _reserved_settlement_successor_digest,
        )
        from alphora._pinned_local_settlement import (
            _reserved_venue_source_locked, _require_reserved_venue_source_locked,
            _require_reserved_venue_predecessor_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _hash
        from alphora.broker._local_venue_events import _install_local_venue_events
        from alphora.broker._local_venue_lifecycle import (
            _install_local_venue_lifecycle, _LocalVenueLifecycle,
        )
        from alphora.broker.base import FillEvent

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        now = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
        later = now + timedelta(seconds=1)
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode="+journal)
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute(_RECEIPT_DDL)
                    db.execute(_CAPACITY_DDL)
                    db.execute("BEGIN IMMEDIATE")
                    _install_local_venue_events(db)
                    _install_local_venue_lifecycle(db)
                    db.execute("COMMIT")
                    catalog = _catalog(db)
                    admit(db, catalog, 0, snapshot(db, catalog)[0][0], "first")
                    admit(db, catalog, 1, snapshot(db, catalog)[0][0], "second",
                          shares=3)
                    db.execute("BEGIN IMMEDIATE")
                    venue = _LocalVenueLifecycle(db)

                    def accept(order, event, qty):
                        return venue.accept(event_id=event, client_order_id=order,
                                            session_id="session", policy_revision="policy",
                                            symbol="SPY", side="BUY", quantity=qty,
                                            limit_price=D("50"), at=now)

                    a = accept("first", "accept-a", 2)
                    b = accept("second", "accept-b", 3)
                    def terminal_events():
                        for binding, event, fill_id, qty in (
                                (b, "fill-b", "receipt-b", 3),
                                (a, "fill-a", "receipt-a", 2)):
                            venue.terminate(
                                binding, event_id=event, kind="FILLED", at=later,
                                fill=FillEvent(fill_id, binding.broker_order_id,
                                               binding.client_order_id, "SPY", "BUY",
                                               qty, D("50"), D("0"), later))

                    # Fixture-only preview of the proposed successor. Roll it
                    # back before validating the actual predecessor.
                    pre_source, pre_qty = _reserved_venue_source_locked(
                        db, venue, catalog, scope=scope)
                    prior = _financial_state_evidence_locked(db, catalog)[0]
                    receipts = _receipt_history_locked(db, catalog)
                    reservations = _capacity_history_locked(db, catalog)
                    pins = tuple((row[0], receipts[row[0]-1][6])
                                 for row in reservations)
                    pre_dump = tuple(db.iterdump())
                    db.execute("SAVEPOINT preview")
                    terminal_events()
                    after_source, after_qty = _reserved_venue_source_locked(
                        db, venue, catalog, scope=scope)
                    db.execute("ROLLBACK TO preview")
                    db.execute("RELEASE preview")
                    self.assertEqual(tuple(db.iterdump()), pre_dump)

                    def pre_witness(source, qty):
                        source_pin, _ = _project_source(scope=scope, source=source)
                        cap_pin, _ = _quantity_capacity_evidence(
                            scope=scope, revision=2, prior=prior, source=source,
                            trusted_source_digest=source_pin, quantities=qty,
                            prospective=())
                        return source, qty, (), source_pin, cap_pin

                    args = dict(scope=scope, revision=2, prior=prior,
                                admission_pins=pins,
                                predecessor=pre_witness(pre_source, pre_qty),
                                successor=pre_witness(after_source, after_qty))
                    request = _reserved_settlement_successor_digest(**args)
                    self.assertEqual(_require_reserved_venue_predecessor_locked(
                        db, venue, catalog, trusted_request_digest=request,
                        **args)[1], reservations)
                    # A consistently re-pinned but fabricated ACCEPTED payload
                    # passes the abstract prefix check, not the actual-source gate.
                    fake = pre_source[0][:-1] + ("f"*64,)
                    wrong = dict(args, predecessor=pre_witness(
                        (fake,) + pre_source[1:], pre_qty), successor=pre_witness(
                        (fake,) + after_source[1:], after_qty))
                    wrong_request = _reserved_settlement_successor_digest(**wrong)
                    _require_reserved_settlement_successor_locked(
                        db, catalog, trusted_request_digest=wrong_request, **wrong)
                    with self.assertRaisesRegex(ValueError,
                                                "PINNED_FIRST_SETTLEMENT_UNVERIFIED"):
                        _require_reserved_venue_predecessor_locked(
                            db, venue, catalog,
                            trusted_request_digest=wrong_request, **wrong)
                    self.assertEqual(tuple(db.iterdump()), pre_dump)
                    terminal_events()
                    _require_reserved_venue_source_locked(
                        db, venue, catalog, scope=scope, source=after_source,
                        quantities=after_qty)
                    with self.assertRaises(ValueError):
                        _require_reserved_venue_predecessor_locked(
                            db, venue, catalog, trusted_request_digest=request, **args)
                    db.execute("COMMIT")

                # Verify a cold store, with both acceptances preceding either
                # terminal event and fills occurring in reverse acceptance order.
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("BEGIN IMMEDIATE")
                    venue = _LocalVenueLifecycle(db)
                    orders, fills, events = venue.snapshot()
                    self.assertEqual([e[1] for e in events],
                                     ["accept-a", "accept-b", "fill-b", "fill-a"])
                    expected = (
                        (1, "accept-a", "first", "first-attempt", "ACCEPTED", None,
                         _hash(b"alphora-first-buy-acceptance-v1", (orders[0], events[0]))),
                        (2, "accept-b", "second", "second-attempt", "ACCEPTED", None,
                         _hash(b"alphora-first-buy-acceptance-v1", (orders[1], events[1]))),
                        (3, "fill-b", "second", "second-attempt", "FILLED", "receipt-b",
                         _hash(b"alphora-first-buy-fill-v1",
                               (orders[1], events[1], fills[1], events[2]))),
                        (4, "fill-a", "first", "first-attempt", "FILLED", "receipt-a",
                         _hash(b"alphora-first-buy-fill-v1",
                               (orders[0], events[0], fills[0], events[3]))),
                    )
                    quantities = (2, 3, 3, 2)
                    before_dump = tuple(db.iterdump())
                    self.assertEqual(_reserved_venue_source_locked(
                        db, venue, catalog, scope=scope), (expected, quantities))
                    _require_reserved_venue_source_locked(
                        db, venue, catalog, scope=scope, source=expected,
                        quantities=quantities)
                    # All pins below are fixture-derived, not independent
                    # authentication of an enrolled operational predecessor.
                    prior = _financial_state_evidence_locked(db, catalog)[0]
                    receipts = _receipt_history_locked(db, catalog)
                    reservations = _capacity_history_locked(db, catalog)
                    pins = tuple((row[0], receipts[row[0]-1][6])
                                 for row in reservations)

                    def witness(source, qty):
                        source_pin, _ = _project_source(scope=scope, source=source)
                        cap_pin, _ = _quantity_capacity_evidence(
                            scope=scope, revision=2, prior=prior, source=source,
                            trusted_source_digest=source_pin, quantities=qty,
                            prospective=())
                        return source, qty, (), source_pin, cap_pin

                    args = dict(scope=scope, revision=2, prior=prior,
                                admission_pins=pins,
                                predecessor=witness(expected[:2], quantities[:2]),
                                successor=witness(expected, quantities))
                    request = _reserved_settlement_successor_digest(**args)
                    result = _require_reserved_settlement_successor_locked(
                        db, catalog, trusted_request_digest=request, **args)
                    self.assertEqual(result[1], reservations)

                    # Swap both attempts consistently and rehash the whole
                    # projection: the actual venue/reservation source still vetoes.
                    swapped = tuple(row[:3] + (("second-attempt" if row[2] == "first"
                                                 else "first-attempt"),) + row[4:]
                                    for row in expected)
                    _project_source(scope=scope, source=swapped)
                    for source, qty in ((swapped, quantities), (expected, (2, 3, 2, 2))):
                        with self.assertRaisesRegex(ValueError,
                                                    "PINNED_FIRST_SETTLEMENT_UNVERIFIED"):
                            _require_reserved_venue_source_locked(
                                db, venue, catalog, scope=scope, source=source,
                                quantities=qty)
                    self.assertEqual(tuple(db.iterdump()), before_dump)

                    # Invalid durable rows, not just invalid caller witnesses.
                    for sql in (
                        "UPDATE local_venue_order_v1 SET session_id='foreign' "
                        "WHERE client_order_id='second'",
                        "UPDATE local_venue_order_v1 SET quantity=4 "
                        "WHERE client_order_id='second'",
                        "DELETE FROM financial_capacity_reservations_v1 WHERE order_id='second'",
                    ):
                        db.execute("SAVEPOINT tamper")
                        try:
                            db.execute(sql)
                            tampered = tuple(db.iterdump())
                            with self.assertRaises(ValueError):
                                _reserved_venue_source_locked(db, venue, catalog, scope=scope)
                            self.assertEqual(tuple(db.iterdump()), tampered)
                        finally:
                            db.execute("ROLLBACK TO tamper")
                            db.execute("RELEASE tamper")
                        self.assertEqual(tuple(db.iterdump()), before_dump)
                    db.execute("ROLLBACK")

    def test_wal_current_predecessor_rejects_stale_settlement_view(self):
        # Synthetic stores only. Independent pins must come from the current
        # protected owner, never from the connection being checked. An
        # immutable URI can ignore committed WAL frames despite a valid schema.
        from alphora._financial_capacity_reservation import (
            _require_settlement_reservation_coverage_locked,
        )
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = ((1, "accepted", "first", "first-attempt", "ACCEPTED",
                   None, "a"*64),)
        source_pin, _ = _project_source(scope=scope, source=source)

        def pins(snap, revision, prospective):
            args = dict(scope=scope, revision=revision, prior=snap[0][0],
                        source=source, trusted_source_digest=source_pin,
                        quantities=(2,), prospective=prospective)
            witness, _ = _quantity_capacity_evidence(**args)
            return dict(args, trusted_capacity_digest=witness)

        def check(reader, db, catalog, evidence):
            if reader is _require_recovery_receipt_capacity_locked:
                evidence = dict(evidence, posted=(),
                                trusted_prefix_digest=_effect_prefix_digest(()),
                                other_operation_receipts=1, other_additional_rows=0,
                                other_additional_encoded_bytes=0, other_max_cell_units=128)
            db.execute("BEGIN")
            try:
                return reader(db, catalog, **evidence)
            finally:
                db.execute("ROLLBACK")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "financial.db"
            with closing(sqlite3.connect(path, isolation_level=None)) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                writer.execute("PRAGMA synchronous=FULL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute(_RECEIPT_DDL)
                writer.execute(_CAPACITY_DDL)
                catalog = _catalog(writer)
                genesis = snapshot(writer, catalog)
                admit(writer, catalog, 0, genesis[0][0], "first")
                old = snapshot(writer, catalog)
                self.assertEqual(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(),
                                 (0, 0, 0))
                admit(writer, catalog, 1, old[0][0], "second", shares=3)
                current = snapshot(writer, catalog)
                self.assertNotEqual(current[0][0], old[0][0])
                old_pins = pins(old, 1, ())
                current_pins = pins(current, 2, (("second", "second-attempt", 3),))
                readers = (_require_settlement_reservation_coverage_locked,
                           _require_recovery_receipt_capacity_locked)
                with closing(sqlite3.connect(path.as_uri()+"?mode=rw", uri=True,
                                             isolation_level=None)) as fresh, \
                     closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",
                                             uri=True, isolation_level=None)) as stale:
                    self.assertEqual(snapshot(fresh, catalog), current)
                    self.assertEqual(snapshot(stale, catalog), old)
                    for reader in readers:
                        with self.subTest(reader=reader.__name__):
                            check(reader, fresh, catalog, current_pins)
                            with self.assertRaises(ValueError):
                                check(reader, fresh, catalog, old_pins)
                            with self.assertRaises(ValueError):
                                check(reader, stale, catalog, current_pins)
                    self.assertEqual(snapshot(writer, catalog), current)

    def test_mixed_epoch_history_rejected_by_both_recovery_checks(self):
        from alphora._financial_capacity_reservation import (
            _require_settlement_reservation_coverage_locked,
        )
        from alphora._financial_operation_receipt import (
            _receipt_row, _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        source = ((1, "accepted", "first", "first-attempt", "ACCEPTED",
                   None, "a"*64),)
        for journal in ("DELETE", "WAL"):
            for first_epoch, next_epoch in (("epoch-a", "epoch-b"),
                                            ("epoch-b", "epoch-a")):
                with self.subTest(journal=journal, first_epoch=first_epoch), \
                        tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "financial.db"
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode="+journal)
                        db.execute("PRAGMA synchronous=FULL")
                        db.execute(_RECEIPT_DDL)
                        db.execute(_CAPACITY_DDL)
                        catalog = _catalog(db)
                        initial = snapshot(db, catalog)
                        with patch.dict(IDENTITY, epoch=first_epoch):
                            admit(db, catalog, 0, initial[0][0], "first")
                        committed = snapshot(db, catalog)

                        def check(reader, epoch, revision):
                            scope = ("portfolio", "authority", epoch,
                                     "session", "policy")
                            prior = _financial_state_evidence_locked(db, catalog)[0]
                            source_pin, _ = _project_source(scope=scope, source=source)
                            evidence = dict(scope=scope, revision=revision, prior=prior,
                                            source=source, trusted_source_digest=source_pin,
                                            quantities=(2,), prospective=())
                            pin, _ = _quantity_capacity_evidence(**evidence)
                            if reader is _require_recovery_receipt_capacity_locked:
                                evidence.update(
                                    posted=(), trusted_prefix_digest=_effect_prefix_digest(()),
                                    other_operation_receipts=1, other_additional_rows=0,
                                    other_additional_encoded_bytes=0, other_max_cell_units=128)
                            return reader(db, catalog, **evidence,
                                          trusted_capacity_digest=pin)

                        readers = (_require_settlement_reservation_coverage_locked,
                                   _require_recovery_receipt_capacity_locked)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            # Positive control: same-epoch synthetic fixture.
                            for reader in readers:
                                check(reader, first_epoch, 1)
                            # Test-only raw insertion models pre-existing mixed history.
                            # Do not use the append helper: it may later reject such history.
                            row = _receipt_row(
                                portfolio="portfolio", authority="authority",
                                epoch=next_epoch, revision=1, prior=committed[0][0],
                                operation="other-epoch-operation", request_digest="b"*64)
                            db.execute("INSERT INTO financial_operation_receipts_v1 "
                                       "VALUES (?,?,?,?,?,?,?)", row)
                            mixed = _financial_state_evidence_locked(db, catalog)
                            for reader in readers:
                                for epoch in (first_epoch, next_epoch):
                                    with self.subTest(reader=reader.__name__, epoch=epoch), \
                                            self.assertRaises(ValueError):
                                        check(reader, epoch, 2)
                            self.assertEqual(_financial_state_evidence_locked(db, catalog),
                                             mixed)
                        finally:
                            db.execute("ROLLBACK")
                        self.assertEqual(snapshot(db, catalog), committed)
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        self.assertEqual(snapshot(db, catalog), committed)

    def test_concurrent_admissions_share_one_predecessor_and_budget(self):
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
                barrier = Barrier(2, timeout=10)

                def contender(order):
                    with closing(sqlite3.connect(
                            path, isolation_level=None, timeout=15)) as db:
                        db.execute("PRAGMA synchronous=FULL")
                        barrier.wait()
                        try:
                            admit(db, catalog, 0, genesis[0][0], order)
                        except ValueError as exc:
                            if str(exc) not in (
                                    "stale predecessor",
                                    "FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED"):
                                raise
                            return None
                        return order

                with patch(LIMIT, 5), ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(contender, order)
                               for order in ("first", "second")]
                    outcomes = [f.result(timeout=30) for f in futures]
                winners = [order for order in outcomes if order is not None]
                self.assertEqual(len(winners), 1)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    committed = snapshot(db, catalog)
                    self.assertEqual((len(committed[1]), len(committed[2])), (1, 1))
                    self.assertEqual(committed[2][0][3], winners[0])
                    # A fresh predecessor does not make the losing admission safe.
                    loser = "second" if winners[0] == "first" else "first"
                    with patch(LIMIT, 5), self.assertRaisesRegex(
                            ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                        admit(db, catalog, 1, committed[0][0], loser)
                    self.assertEqual(snapshot(db, catalog), committed)

    def test_abrupt_exit_before_and_after_capacity_commit(self):
        # Fresh subprocesses deliberately bypass Python cleanup. No dispatch,
        # financial mutation beyond synthetic receipts, or market connectivity.
        child = """
import os
import runpy
import sqlite3
import sys
from unittest.mock import patch
ns = runpy.run_path(sys.argv[1])
db = sqlite3.connect(sys.argv[2], isolation_level=None)
db.execute("PRAGMA synchronous=FULL")
catalog = ns["_catalog"](db)
initial = ns["snapshot"](db, catalog)
with patch(ns["LIMIT"], 5):
    ns["admit"](db, catalog, 0, initial[0][0], "first",
                crash=sys.argv[3] == "before")
os._exit(74)
"""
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
                for phase, status in (("before", 73), ("after", 74)):
                    result = subprocess.run(
                        [sys.executable, "-c", child, str(Path(__file__).resolve()),
                         str(path), phase], capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, status, result.stderr)
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        recovered = snapshot(db, catalog)
                        if phase == "before":
                            self.assertEqual(recovered, genesis)
                        else:
                            self.assertEqual((len(recovered[1]), len(recovered[2])), (1, 1))
                            self.assertEqual(recovered[2][0][3], "first")
                            with patch(LIMIT, 5), self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                                admit(db, catalog, 1, recovered[0][0], "second")
                            self.assertEqual(snapshot(db, catalog), recovered)

    def test_settlement_receipt_must_follow_durable_enrollment(self):
        # Synthetic receipt-only posting, not operational settlement. Even
        # a correctly hashed historical request cannot precede its admission.
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
            _contiguous_recovery_digest,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "accepted", "first", "first-attempt", "ACCEPTED", None, "a"*64),
            (2, "filled", "first", "first-attempt", "FILLED", "fill", "b"*64),
        )
        pin, effects = _project_source(scope=scope, source=source)

        def post(db, catalog, revision):
            db.execute("BEGIN IMMEDIATE")
            prior = _financial_state_evidence_locked(db, catalog)[0]
            operation = "settlement"
            request = _contiguous_recovery_digest(
                scope=scope, revision=revision, prior=prior, loss="loss",
                operation=operation, source=source, trusted_source_digest=pin,
                posted=(), trusted_prefix_digest=_effect_prefix_digest(()), end=1)
            _append_receipt_locked(
                db, catalog, **IDENTITY, revision=revision, prior=prior,
                operation=operation, request_digest=request)
            db.execute("COMMIT")

        for journal in ("DELETE", "WAL"):
            for premature in (False, True):
                with self.subTest(journal=journal, premature=premature), \
                        tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "financial.db"
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        self.assertEqual(db.execute(
                            "PRAGMA journal_mode=" + journal).fetchone()[0].upper(),
                            journal)
                        db.execute(_RECEIPT_DDL)
                        db.execute(_CAPACITY_DDL)
                        catalog = _catalog(db)
                        if premature:
                            post(db, catalog, 0)
                            admit(db, catalog, 1, snapshot(db, catalog)[0][0],
                                  "first")
                        else:
                            admit(db, catalog, 0, snapshot(db, catalog)[0][0],
                                  "first")
                            post(db, catalog, 1)
                        committed = snapshot(db, catalog)
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        self.assertEqual(snapshot(db, catalog), committed)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            args = dict(scope=scope, revision=2,
                                        prior=committed[0][0], source=source,
                                        trusted_source_digest=pin,
                                        quantities=(2, 2), prospective=())
                            witness, _ = _quantity_capacity_evidence(**args)
                            def check():
                                return _require_recovery_receipt_capacity_locked(
                                    db, catalog, **args,
                                    trusted_capacity_digest=witness, posted=effects,
                                    trusted_prefix_digest=_effect_prefix_digest(effects),
                                    trusted_loss="loss", posted_receipts=((1 if premature else 2,
                                                      "loss", 2, 1),),
                                    other_operation_receipts=1,
                                    other_additional_rows=0,
                                    other_additional_encoded_bytes=0,
                                    other_max_cell_units=128)
                            if premature:
                                with self.assertRaisesRegex(
                                        ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                                    check()
                            else:
                                self.assertEqual(check(), committed[0])
                            self.assertEqual(
                                _financial_state_evidence_locked(db, catalog),
                                committed[0])
                        finally:
                            db.execute("ROLLBACK")

    def test_multiple_order_historical_prefix_enrollment(self):
        """Each historical receipt must cover only already enrolled orders.

        Synthetic receipt history only; no authenticated economic posting.
        A trailing ACCEPTED event is bound by the receipt even when it
        contributes no effect to the interval being posted.
        """
        from alphora._financial_operation_receipt import (
            _require_recovery_receipt_capacity_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
            _contiguous_recovery_digest,
        )
        from alphora._settlement_request_evidence import _effect_prefix_digest

        scope = ("portfolio", "authority", "epoch", "session", "policy")
        source = (
            (1, "accept-first", "first", "first-attempt", "ACCEPTED", None, "a"*64),
            (2, "fill-first", "first", "first-attempt", "FILLED", "fill-a", "b"*64),
            (3, "accept-second", "second", "second-attempt", "ACCEPTED", None, "c"*64),
            (4, "fill-second", "second", "second-attempt", "FILLED", "fill-b", "d"*64),
        )
        pin, effects = _project_source(scope=scope, source=source)

        def post(db, catalog, revision, source_count, start, end):
            historical = source[:source_count]
            historical_pin, _ = _project_source(scope=scope, source=historical)
            db.execute("BEGIN IMMEDIATE")
            prior = _financial_state_evidence_locked(db, catalog)[0]
            operation = "settle-" + str(revision)
            request = _contiguous_recovery_digest(
                scope=scope, revision=revision, prior=prior, loss="loss",
                operation=operation, source=historical,
                trusted_source_digest=historical_pin, posted=effects[:start],
                trusted_prefix_digest=_effect_prefix_digest(effects[:start]),
                end=end)
            _append_receipt_locked(
                db, catalog, **IDENTITY, revision=revision, prior=prior,
                operation=operation, request_digest=request)
            db.execute("COMMIT")

        for journal in ("DELETE", "WAL"):
            for premature in (False, True):
                with self.subTest(journal=journal, premature=premature), \
                        tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "financial.db"
                    first_count = 3 if premature else 2
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        self.assertEqual(db.execute(
                            "PRAGMA journal_mode=" + journal).fetchone()[0].upper(),
                            journal)
                        db.execute(_RECEIPT_DDL)
                        db.execute(_CAPACITY_DDL)
                        catalog = _catalog(db)
                        admit(db, catalog, 0, snapshot(db, catalog)[0][0], "first")
                        post(db, catalog, 1, first_count, 0, 1)
                        admit(db, catalog, 2, snapshot(db, catalog)[0][0], "second")
                        post(db, catalog, 3, 4, 1, 2)
                        committed = snapshot(db, catalog)
                        self.assertEqual((len(committed[1]), len(committed[2])),
                                         (4, 2))
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        self.assertEqual(snapshot(db, catalog), committed)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            args = dict(scope=scope, revision=4,
                                        prior=committed[0][0], source=source,
                                        trusted_source_digest=pin,
                                        quantities=(2, 2, 2, 2), prospective=())
                            witness, _ = _quantity_capacity_evidence(**args)
                            def check():
                                return _require_recovery_receipt_capacity_locked(
                                    db, catalog, **args,
                                    trusted_capacity_digest=witness, posted=effects,
                                    trusted_prefix_digest=_effect_prefix_digest(effects),
                                    trusted_loss="loss", posted_receipts=((2, "loss", first_count, 1),
                                                     (4, "loss", 4, 2)),
                                    other_operation_receipts=1,
                                    other_additional_rows=0,
                                    other_additional_encoded_bytes=0,
                                    other_max_cell_units=128)
                            if premature:
                                with self.assertRaisesRegex(
                                        ValueError, "FINANCIAL_OPERATION_RECEIPT_UNVERIFIED"):
                                    check()
                            else:
                                self.assertEqual(check(), committed[0])
                            self.assertEqual(
                                _financial_state_evidence_locked(db, catalog),
                                committed[0])
                        finally:
                            db.execute("ROLLBACK")
                        self.assertEqual(snapshot(db, catalog), committed)
