"""Synthetic close/open evidence; no runtime rollover or venue authorization."""
from contextlib import closing as closing_db
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D, localcontext
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from alphora.broker.base import BrokerAccountSnapshot
from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.paper_config import PaperRiskConfig
from alphora.research.session_calendar import VenueDay, inspect_session_calendar
from alphora.reservations import OfflineReservations, PaperBookSnapshot
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_rollover_flat import (
    FlatBoundaryView, preflight_flat_opening, recheck_flat_opening_on_book,
    recheck_flat_opening_in_owner_transaction,
)

ET = ZoneInfo("America/New_York")
A, B, E = (letter * 64 for letter in "abe")
PRIOR, NEXT = "2026-11-27", "2026-11-30"


def at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


class FlatOpeningTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        self.store = SessionEquityCheckpoint(self.conn)
        days = (
            VenueDay(date(2026, 11, 27), "EARLY_CLOSE", at(27, 9, 30),
                     at(27, 13), at(26, 12)),
            VenueDay(date(2026, 11, 28), "CLOSED", None, None, at(26, 12), "WEEKEND"),
            VenueDay(date(2026, 11, 29), "CLOSED", None, None, at(26, 12), "WEEKEND"),
            VenueDay(date(2026, 11, 30), "REGULAR", at(30, 9, 30),
                     at(30, 16), at(26, 12)),
        )
        self.calendar = inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[-1].day,
            source="synthetic", revision="1", license_claim="synthetic",
            as_of=at(26, 13))
        initial = self.store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
        self.state = self.store.observe(
            session_id=PRIOR, equity=D("105000"), receipt=B,
            expected_revision=initial.revision, reconciled=True, marks_verified=True)
        self.close, self.open = self.views(self.state)

    def views(self, state):
        cash = state.last_equity
        pnl = cash - state.opening_equity
        book = PaperBookSnapshot(cash=cash, reserved_cash=D(0),
                                 available_cash=cash, positions=(), pending=(),
                                 halted=False, session_id=state.session_id,
                                 realized_pnl=cash - state.policy.starting_equity_usd,
                                 session_open_equity=state.opening_equity)
        venue = BrokerAccountSnapshot(mode="paper", equity=cash,
                                      session_open_equity=state.opening_equity,
                                      cash=cash, reserved_cash=D(0),
                                      available_cash=cash, day_pnl=pnl)
        return (FlatBoundaryView(at(27, 13), book, venue, (), (), (), B),
                FlatBoundaryView(at(30, 9, 30), book, venue, (), (), (), E))

    def check(self, **overrides):
        params = dict(state=self.state, closing=self.close, opening=self.open,
                      calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                      expected_venue_mic="XNYS", next_session=NEXT,
                      expected_final_mark_receipt=B, expected_opening_receipt=E,
                      expected_policy_receipt=self.state.policy_receipt)
        params.update(overrides)
        return preflight_flat_opening(**params)

    def test_cash_only_opening_exact_replay_and_utc_alias(self):
        result = self.check()
        self.assertEqual(result.opening_equity, D("105000.00"))
        self.assertEqual(result.expected_revision, self.state.revision)
        self.assertEqual(result.opening_source_receipt, E)
        self.assertEqual(self.store.snapshot(), self.state)
        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(result, self.check(
                closing=replace(self.close, as_of=self.close.as_of.astimezone(timezone.utc)),
                opening=replace(self.open, as_of=self.open.as_of.astimezone(timezone.utc))))
        self.assertNotEqual(result.receipt, self.check(
            opening=replace(self.open, source_receipt="f" * 64),
            expected_opening_receipt="f" * 64).receipt)

    def test_close_cannot_substitute_for_open_and_evidence_must_be_distinct(self):
        for changed in (replace(self.open, as_of=at(30, 9, 29)),
                        replace(self.open, as_of=at(30, 9, 31)),
                        replace(self.open, as_of=self.close.as_of),
                        replace(self.open, source_receipt=B)):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.check(opening=changed)
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_FINAL_RECEIPT_MISMATCH"):
            self.check(closing=replace(self.close, source_receipt=A))
        self.assertEqual(self.store.snapshot(), self.state)

    def test_both_boundary_receipts_are_pinned_and_prior_baseline_is_bound(self):
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_OPENING_RECEIPT_MISMATCH"):
            self.check(opening=replace(self.open, source_receipt="f" * 64))
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_REUSED_BOUNDARY_RECEIPT"):
            self.check(opening=replace(self.open, source_receipt=B),
                       expected_opening_receipt=B)
        original = self.check()
        for state in (replace(self.state, opening_receipt="c" * 64),
                      replace(self.state, opening_equity=D("101000"))):
            close, opening = self.views(state)
            with self.subTest(state=state):
                self.assertNotEqual(original.receipt, self.check(
                    state=state, closing=close, opening=opening).receipt)
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_CHECKPOINT_MISMATCH"):
            self.check(state=replace(self.state, observations=2))
        # Compare shape-valid synthetic states at the same revision to
        # isolate the observation-count contribution to the receipt.
        one = replace(self.state, revision=2)
        two = replace(one, observations=2)
        self.assertNotEqual(self.check(state=one).receipt,
                            self.check(state=two).receipt)
        self.assertEqual(self.store.snapshot(), self.state)

    def test_candidate_rollover_outer_rollback_and_file_restart(self):
        # Synthetic candidate only: verify actual SQLite durability, not
        # a runtime OMS/calendar authority or process-death simulation.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "checkpoint.db"
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                old = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("105000"), receipt=B,
                                      expected_revision=old.revision, reconciled=True,
                                      marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                args = dict(previous_session=candidate.previous_session,
                            next_session=candidate.next_session,
                            opening_equity=candidate.opening_equity,
                            opening_receipt=candidate.receipt,
                            expected_revision=candidate.expected_revision,
                            reconciled=True, zero_pending=True, verified_calendar=True)
                db.execute("BEGIN IMMEDIATE")
                store.rollover(**args)
                db.execute("ROLLBACK")
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.snapshot(), state)
                rolled = store.rollover(**args)
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.rollover(**args), rolled)
                halted = store.observe(session_id=NEXT, equity=D("102900"),
                                       receipt="1" * 64, expected_revision=rolled.revision,
                                       reconciled=True, marks_verified=True)
                self.assertTrue(halted.halted)
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                self.assertEqual(store.rollover(**args), halted)
                with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                    store.rollover(**dict(args, opening_receipt="f" * 64))
                self.assertTrue(store.snapshot().halted)

    def test_process_death_at_checkpoint_commit_boundary(self):
        # Real child-process termination on a local temporary SQLite file.
        # No venue/OMS calls; this proves isolated checkpoint durability only.
        child = """
import os
import sqlite3
import sys
from decimal import Decimal as D
from alphora.session_equity import SessionEquityCheckpoint

path, phase, previous, following, equity, receipt, revision = sys.argv[1:]
db = sqlite3.connect(path, isolation_level=None)
db.execute("PRAGMA synchronous=FULL")
store = SessionEquityCheckpoint(db)
db.execute("BEGIN IMMEDIATE")
if phase == "halt":
    result = store.observe(session_id=following, equity=D("102900"),
                           receipt="1" * 64, expected_revision=int(revision),
                           reconciled=True, marks_verified=True)
    assert result.halted
else:
    result = store.rollover(previous_session=previous, next_session=following,
                            opening_equity=D(equity), opening_receipt=receipt,
                            expected_revision=int(revision), reconciled=True,
                            zero_pending=True, verified_calendar=True)
    assert result.session_id == following
if phase != "uncommitted":
    db.execute("COMMIT")
os._exit(73)
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "crash.db"
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                store = SessionEquityCheckpoint(db)
                genesis = store.bootstrap(PRIOR, D("100000"), A,
                                          proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("105000"),
                                      receipt=B, expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
            args = dict(previous_session=PRIOR, next_session=NEXT,
                        opening_equity=candidate.opening_equity,
                        opening_receipt=candidate.receipt,
                        expected_revision=candidate.expected_revision,
                        reconciled=True, zero_pending=True, verified_calendar=True)

            def crash(phase, revision):
                result = subprocess.run(
                    [sys.executable, "-c", child, str(path), phase, PRIOR, NEXT,
                     str(candidate.opening_equity), candidate.receipt, str(revision)],
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 73, result.stderr)

            crash("uncommitted", candidate.expected_revision)
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                self.assertEqual(SessionEquityCheckpoint(db).snapshot(), state)
            crash("committed", candidate.expected_revision)
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                rolled = store.snapshot()
                self.assertEqual(rolled.session_id, NEXT)
                self.assertEqual(rolled.opening_equity, D("105000"))
                self.assertEqual(rolled.revision, state.revision + 1)
                self.assertEqual(store.rollover(**args), rolled)
            crash("halt", rolled.revision)
            with closing_db(sqlite3.connect(path, isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                halted = store.snapshot()
                self.assertTrue(halted.halted)
                self.assertEqual(halted.last_equity, D("102900"))
                self.assertEqual(halted.revision, rolled.revision + 1)
                self.assertEqual(store.rollover(**args), halted)
                with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                    store.rollover(**dict(args, opening_receipt="f" * 64))
                self.assertEqual(store.snapshot(), halted)

    def test_stale_candidate_rejected_after_second_connection_observes_mark(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cas.db"
            with closing_db(sqlite3.connect(path, isolation_level=None)) as first, closing_db(
                    sqlite3.connect(path, isolation_level=None)) as second:
                store = SessionEquityCheckpoint(first)
                other = SessionEquityCheckpoint(second)
                genesis = store.bootstrap(PRIOR, D("100000"), A,
                                          proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("105000"),
                                      receipt=B, expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                # Identical equity, different receipt: comparing cash alone
                # cannot establish that the close evidence is still current.
                newer = other.observe(session_id=PRIOR, equity=state.last_equity,
                                      receipt="2" * 64, expected_revision=state.revision,
                                      reconciled=True, marks_verified=True)
                with self.assertRaisesRegex(ValueError, "STALE_SESSION_REVISION"):
                    store.rollover(previous_session=PRIOR, next_session=NEXT,
                                   opening_equity=candidate.opening_equity,
                                   opening_receipt=candidate.receipt,
                                   expected_revision=candidate.expected_revision,
                                   reconciled=True, zero_pending=True,
                                   verified_calendar=True)
                self.assertEqual(store.snapshot(), newer)
                self.assertEqual(other.snapshot(), newer)

    def test_any_held_position_or_open_order_fails_closed(self):
        for change in (
            {"book": replace(self.open.book, positions=(("SPY", 1, D("50")),))},
            {"book": replace(self.open.book, pending=(("a", "SPY", 1, D("50")),))},
            {"venue_positions": ("position",)},
            {"venue_open_orders": ("order",)},
            {"ledger_open_orders": ("order",)},
            {"ledger_open_orders": []},
        ):
            for key, view in (("closing", self.close), ("opening", self.open)):
                with self.subTest(change=change, boundary=key), self.assertRaisesRegex(
                    ValueError, "FLAT_ROLLOVER_EXPOSURE_UNSUPPORTED"):
                    self.check(**{key: replace(view, **change)})
        self.assertEqual(self.store.snapshot(), self.state)

    def test_cash_fees_halt_and_policy_conflicts_fail_closed(self):
        for changed in (
            replace(self.open, book=replace(self.open.book, cash=D("104999.99"))),
            replace(self.open, book=replace(self.open.book, realized_pnl=D("4999.99"))),
            replace(self.open, book=replace(self.open.book, reserved_cash=D(".01"))),
            replace(self.open, book=replace(self.open.book, halted=True)),
            replace(self.open, venue=replace(self.open.venue, equity=D("105000.001"))),
            replace(self.open, venue=replace(self.open.venue, day_pnl=D("4999.99"))),
            replace(self.open, venue=replace(self.open.venue, mode="live")),
            replace(self.open, book=replace(self.open.book, session_id=NEXT)),
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.check(opening=changed)
        for changes in ({"expected_policy_receipt": A},
                        {"expected_final_mark_receipt": A},
                        {"state": replace(self.state, halted=True)},
                        {"state": replace(self.state, last_equity=D("98000"))}):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                ValueError, "FLAT_ROLLOVER_CHECKPOINT_MISMATCH"):
                self.check(**changes)
        self.assertEqual(self.store.snapshot(), self.state)

    def test_matching_but_impossible_realized_pnl_fails_closed(self):
        for pnl in (D("0"), D("4999.99"), D("5000.01")):
            with self.subTest(pnl=pnl):
                close = replace(self.close, book=replace(self.close.book, realized_pnl=pnl))
                opening = replace(self.open, book=replace(self.open.book, realized_pnl=pnl))
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_REALIZED_PNL_MISMATCH"):
                    self.check(closing=close, opening=opening)
                self.assertEqual(self.store.snapshot(), self.state)

    def test_matching_stale_book_opening_equity_is_rejected(self):
        # Both supplied views can agree on the wrong denominator even while
        # their cash, realized P&L, checkpoint and venue all reconcile.
        state = replace(self.state, opening_equity=D("101000"))
        close, opening = self.views(state)
        self.assertEqual(self.check(state=state, closing=close,
                                    opening=opening).opening_equity, D("105000"))
        for value in (D("100000"), D("101000.01"), D("100999.99")):
            stale_close = replace(close, book=replace(
                close.book, session_open_equity=value))
            stale_open = replace(opening, book=replace(
                opening.book, session_open_equity=value))
            for a, b in ((stale_close, opening), (close, stale_open),
                         (stale_close, stale_open)):
                with self.subTest(value=value, closing=a, opening=b):
                    with self.assertRaisesRegex(
                            ValueError, "FLAT_ROLLOVER_BOOK_OPENING_EQUITY_MISMATCH"):
                        self.check(state=state, closing=a, opening=b)
        self.assertEqual(self.store.snapshot(), self.state)

    def test_durable_checkpoint_cannot_override_runtime_book_baseline(self):
        # Actual file-backed book remains genesis-only. A separately advanced
        # checkpoint is not sufficient to authorize a different denominator.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.db"
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                initial = store.bootstrap("2026-11-25", D("100000"), A,
                                          proven_new_book=True)
                marked = store.observe(
                    session_id="2026-11-25", equity=D("101000"), receipt="c" * 64,
                    expected_revision=initial.revision, reconciled=True,
                    marks_verified=True)
                rolled = store.rollover(
                    previous_session=marked.session_id, next_session=PRIOR,
                    opening_equity=D("101000"), opening_receipt="d" * 64,
                    expected_revision=marked.revision, reconciled=True,
                    zero_pending=True, verified_calendar=True)
                state = store.observe(
                    session_id=PRIOR, equity=D("100000"), receipt=B,
                    expected_revision=rolled.revision, reconciled=True,
                    marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                args = dict(expected_candidate=candidate, calendar=self.calendar,
                            expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt)
                before = book.snapshot()
                self.assertEqual(before.session_open_equity, D("100000"))
                self.assertEqual(before.cash, state.last_equity)
                self.assertEqual(state.opening_equity, D("101000"))
                with self.assertRaisesRegex(
                        ValueError, "FLAT_ROLLOVER_BOOK_OPENING_EQUITY_MISMATCH"):
                    recheck_flat_opening_on_book(book, close, opening, **args)
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(store.snapshot(), state)
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                with self.assertRaisesRegex(
                        ValueError, "FLAT_ROLLOVER_BOOK_OPENING_EQUITY_MISMATCH"):
                    recheck_flat_opening_on_book(book, close, opening, **args)
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(SessionEquityCheckpoint(book._db).snapshot(), state)

    def test_actual_flat_book_guard_survives_reopen_and_blocks_candidate(self):
        # A real durable flat book and ledger plus the offline paper
        # venue: no dispatch, no live data, no runtime rollover mutation.
        with tempfile.TemporaryDirectory() as folder, closing_db(
                sqlite3.connect(":memory:", isolation_level=None)) as db:
            path = Path(folder) / "book.db"
            store = SessionEquityCheckpoint(db)
            genesis = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
            state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                  expected_revision=genesis.revision,
                                  reconciled=True, marks_verified=True)
            venue = PaperBrokerAdapter()
            with closing_db(OrderLedger(Path(folder) / "ledger.db", session_id=PRIOR)) as ledger:
                def view(book, when, receipt):
                    return FlatBoundaryView(when, book.snapshot(), venue.account_snapshot(),
                                            venue.positions(), venue.open_orders(),
                                            ledger.open_orders(), receipt)

                with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                    close = view(book, at(27, 13), B)
                    opening = view(book, at(30, 9, 30), E)
                    result = self.check(state=state, closing=close, opening=opening)
                    self.assertEqual(result.opening_equity, D("100000"))
                    self.assertIsNotNone(book.begin_reconciliation())
                # Interrupted CHECKING must remain guarded across reopen.
                with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                    self.assertTrue(book.reconciliation_guarded())
                    for phase in ("checking", "fatal"):
                        if phase == "fatal":
                            book.finish_reconciliation(None, fatal=True)
                        with self.subTest(phase=phase):
                            opening = view(book, at(30, 9, 30), E)
                            self.assertTrue(opening.book.halted)
                            with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
                                self.check(state=state, closing=close, opening=opening)
                    self.assertEqual(store.snapshot(), state)
                with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                    self.assertTrue(book.reconciliation_guarded())
                    self.assertTrue(book.snapshot().halted)

    def test_synthetic_checkpoint_105k_and_95k_opening_halt_boundaries(self):
        # Only the inert checkpoint is mutated here. The flags intentionally
        # remain synthetic; this does not exercise runner/OMS rollover.
        for start, close, safe, floor, loss in (
            ("100000", "105000", "102900.01", "102900.00", "102000.00"),
            ("95000", "95000", "93100.01", "93100.00", "93099.99"),
        ):
            with self.subTest(start=start), closing_db(sqlite3.connect(
                    ":memory:", isolation_level=None)) as db:
                store = SessionEquityCheckpoint(db)
                old = store.bootstrap(
                    PRIOR, D(start), A, proven_new_book=True,
                    policy=PaperRiskConfig(starting_equity_usd=D(start)))
                state = store.observe(session_id=PRIOR, equity=D(close), receipt=B,
                                      expected_revision=old.revision,
                                      reconciled=True, marks_verified=True)
                closing, opening = self.views(state)
                candidate = self.check(state=state, closing=closing, opening=opening,
                                       expected_policy_receipt=state.policy_receipt)
                args = dict(previous_session=candidate.previous_session,
                            next_session=candidate.next_session,
                            opening_equity=candidate.opening_equity,
                            opening_receipt=candidate.receipt,
                            expected_revision=candidate.expected_revision,
                            reconciled=True, zero_pending=True, verified_calendar=True)
                rolled = store.rollover(**args)
                self.assertEqual(store.rollover(**args), rolled)
                self.assertEqual(rolled.opening_equity, D(close))
                with localcontext() as ctx:
                    ctx.prec = 3
                    for index, (value, halted) in enumerate((
                        (safe, False), (floor, True), (loss, True), (close, True),
                    ), start=1):
                        current = store.snapshot()
                        next_state = store.observe(
                            session_id=NEXT, equity=D(value), receipt=str(index) * 64,
                            expected_revision=current.revision, reconciled=True,
                            marks_verified=True)
                        self.assertIs(next_state.halted, halted)


    def test_locked_opening_recheck_rejects_retained_evidence_after_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.db"
            older = "d" * 64
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                intermediate = store.observe(
                    session_id=PRIOR, equity=D("100000"), receipt=older,
                    expected_revision=initial.revision,
                    reconciled=True, marks_verified=True)
                state = store.observe(
                    session_id=PRIOR, equity=D("100000"), receipt=B,
                    expected_revision=intermediate.revision,
                    reconciled=True, marks_verified=True)
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                self.assertEqual(store.snapshot(), state)
                close, opening = self.views(state)
                before = tuple(book._db.iterdump())
                changes = book._db.total_changes

                def recheck(receipt):
                    view = replace(opening, source_receipt=receipt)
                    # The pure comparison has no access to retained receipts.
                    candidate = self.check(
                        state=state, closing=close, opening=view,
                        expected_opening_receipt=receipt)
                    actual = recheck_flat_opening_on_book(
                        book, close, view, expected_candidate=candidate,
                        calendar=self.calendar,
                        expected_calendar_sha256=self.calendar.sha256,
                        expected_venue_mic="XNYS", next_session=NEXT,
                        expected_final_mark_receipt=B,
                        expected_opening_receipt=receipt,
                        expected_policy_receipt=state.policy_receipt)
                    self.assertEqual(actual, candidate)

                for retained in (A, older):
                    with self.subTest(receipt=retained):
                        with self.assertRaisesRegex(
                                ValueError, "FLAT_ROLLOVER_RETAINED_OPENING_RECEIPT"):
                            recheck(retained)
                        self.assertFalse(book._db.in_transaction)
                        self.assertEqual(book._db.total_changes, changes)
                        self.assertEqual(tuple(book._db.iterdump()), before)
                recheck(E)
                self.assertEqual(book._db.total_changes, changes)
                self.assertEqual(tuple(book._db.iterdump()), before)
                self.assertEqual(store.snapshot(), state)

    def test_same_store_recheck_locks_book_and_rejects_stale_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.db"
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                genesis = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                      expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                args = dict(expected_candidate=candidate, calendar=self.calendar,
                            expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt)
                def recheck(**changes):
                    return recheck_flat_opening_on_book(
                        book, close, opening, **dict(args, **changes))

                before = book.snapshot()
                snapshot = book._snapshot
                with closing_db(sqlite3.connect(path, timeout=0,
                                               isolation_level=None)) as contender:
                    def locked_snapshot():
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            contender.execute("BEGIN IMMEDIATE")
                        return snapshot()
                    with patch.object(book, "_snapshot", side_effect=locked_snapshot):
                        self.assertEqual(recheck(), candidate)
                    # The recheck must not leave any transaction behind.
                    contender.execute("BEGIN IMMEDIATE")
                    contender.execute("ROLLBACK")
                self.assertEqual(book.snapshot(), before)
                self.assertEqual(store.snapshot(), state)
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_CANDIDATE_MISMATCH"):
                    recheck(expected_candidate=replace(candidate, receipt="f" * 64))
                # Cached preflight evidence cannot conceal a new guard.
                self.assertIsNotNone(book.begin_reconciliation())
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
                    recheck()
                book.finish_reconciliation(None, fatal=True)
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
                    recheck()
                self.assertEqual(store.snapshot(), state)
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as reopened:
                self.assertTrue(reopened.reconciliation_guarded())
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
                    recheck_flat_opening_on_book(reopened, close, opening, **args)

    def test_same_store_recheck_rejects_missing_mismatched_and_stale_state(self):
        with tempfile.TemporaryDirectory() as folder:
            with closing_db(OfflineReservations(Path(folder) / "book.db",
                                                session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                def recheck(state, close, opening):
                    candidate = self.check(state=state, closing=close, opening=opening,
                                           expected_policy_receipt=state.policy_receipt)
                    return recheck_flat_opening_on_book(
                        book, close, opening, expected_candidate=candidate,
                        calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                        expected_venue_mic="XNYS", next_session=NEXT,
                        expected_final_mark_receipt=B, expected_opening_receipt=E,
                        expected_policy_receipt=state.policy_receipt)
                with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                    recheck(self.state, self.close, self.open)
                self.assertIsNone(book._db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='session_equity_checkpoint'"
                ).fetchone())
                genesis = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("105000"), receipt=B,
                                      expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                # Both synthetic boundaries agree, but actual durable cash
                # is still 100k; equality between asserted views is insufficient.
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_BOOK_SNAPSHOT_MISMATCH"):
                    recheck(state, close, opening)
                newer = store.observe(session_id=PRIOR, equity=D("105000"),
                                      receipt="2" * 64, expected_revision=state.revision,
                                      reconciled=True, marks_verified=True)
                with self.assertRaisesRegex(ValueError, "STALE_SESSION_REVISION"):
                    recheck(state, close, opening)
                self.assertEqual(store.snapshot(), newer)
            with closing_db(OfflineReservations(Path(folder) / "other.db",
                                                session_id=PRIOR)) as book:
                store = SessionEquityCheckpoint(book._db)
                genesis = store.bootstrap(
                    PRIOR, D("100000"), A, proven_new_book=True,
                    policy=PaperRiskConfig(daily_loss_fraction=D(".01")))
                state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                      expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_BOOK_POLICY_MISMATCH"):
                    recheck(state, close, opening)
                self.assertEqual(store.snapshot(), state)


    def test_common_owner_flat_candidate_uses_settled_cash_and_epoch(self):
        # Actual book and ledger accounting on one file, using a test-only
        # connection binding. The operational shared constructor and venue
        # reconciliation remain the Lead's integration, not this fixture.
        from alphora.session_equity_history import equity_epoch_snapshot

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "common.db"
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book, closing_db(
                    OrderLedger(path, session_id=PRIOR)) as ledger:
                db = book._db
                store = SessionEquityCheckpoint(db)
                genesis = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                now = at(27, 10)
                buy_id, sell_id = "a" * 64, "b" * 64
                book.reserve_buy(buy_id, PaperAccount(
                    D("100000"), D("100000"), D("100000"), D(0), PRIOR),
                    BuyProposal("SPY", D(50), D("100"), D("99")),
                    fee_budget=D("1"), reconciled=True)
                ledger.create(buy_id, symbol="SPY", side="BUY", qty=50,
                              limit_price=D("100"), stop_price=D("99"), now=now)
                ledger.mark_sent(buy_id, now=now)
                ledger.mark_acked(buy_id, "venue-buy", now=now)
                ledger.record_fill(buy_id, "buy-fill", 50, D("100"), fee=D("1"),
                                   occurred_at=now, now=now)
                book.record_hypothetical_fill(buy_id, "buy-fill", 50, D("100"), fee=D("1"))
                ledger.create(sell_id, symbol="SPY", side="SELL", qty=50,
                              limit_price=D("200.04"), now=now)
                ledger.mark_sent(sell_id, now=now)
                ledger.mark_acked(sell_id, "venue-sell", now=now)
                ledger.record_fill(sell_id, "sell-fill", 50, D("200.04"), fee=D("1"),
                                   occurred_at=now, now=now)
                book.record_hypothetical_sell("sell-fill", "SPY", 50, D("200.04"), fee=D("1"))
                self.assertEqual(book.snapshot().cash, D("105000"))
                self.assertEqual(book.snapshot().session_open_equity, D("100000"))
                state = store.observe(session_id=PRIOR, equity=D("105000"), receipt=B,
                                      expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                identity = dict(authority_id="c" * 64, account_digest="d" * 64,
                                generation=1)
                epoch = equity_epoch_snapshot(db, **identity)
                args = dict(expected_epoch=epoch, expected_candidate=candidate,
                            calendar=self.calendar,
                            expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt, **identity)

                def recheck():
                    return recheck_flat_opening_in_owner_transaction(
                        db, book, ledger, close, opening, **args)

                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_COMMON_OWNER_REQUIRED"):
                    recheck()  # Same file but different connections is not ownership.
                db.execute("ROLLBACK")
                with patch.object(ledger, "_db", db):
                    with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_COMMON_OWNER_REQUIRED"):
                        recheck()
                    db.execute("BEGIN IMMEDIATE")
                    with closing_db(sqlite3.connect(path, timeout=0,
                                                   isolation_level=None)) as contender:
                        self.assertEqual(recheck(), candidate)
                        self.assertTrue(db.in_transaction)
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            contender.execute("BEGIN IMMEDIATE")
                    self.assertEqual(candidate.opening_equity, D("105000"))
                    self.assertEqual(book._meta("starting_cash"), "100000")
                    db.execute("UPDATE reconciliation_guard SET state='FATAL' WHERE id=1")
                    with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
                        recheck()
                    self.assertTrue(db.in_transaction)
                    db.execute("ROLLBACK")
                    db.execute("BEGIN IMMEDIATE")
                    store.observe(session_id=PRIOR, equity=D("105000"), receipt="f" * 64,
                                  expected_revision=state.revision,
                                  reconciled=True, marks_verified=True)
                    with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH_SNAPSHOT"):
                        recheck()
                    self.assertTrue(db.in_transaction)
                    db.execute("ROLLBACK")
                self.assertEqual(book.snapshot(), close.book)
                self.assertEqual(store.snapshot(), state)
                self.assertEqual(ledger.open_orders(), ())

    def test_common_owner_rejects_raw_and_derived_retained_opening_receipts(self):
        from alphora.session_equity_history import equity_epoch_snapshot

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "common.db"
            with closing_db(OfflineReservations(path, session_id=PRIOR)) as book, closing_db(
                    OrderLedger(path, session_id=PRIOR)) as ledger:
                db = book._db
                store = SessionEquityCheckpoint(db)
                genesis = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                # Predict the final state, then retain its derived candidate
                # digest as a non-final mark. The subsequent final mark has
                # the exact revision/observation count bound by that digest.
                target = replace(genesis, last_equity=D("100000"),
                                 last_mark_receipt=B, revision=2, observations=2)
                collision = self.check(state=target, closing=self.views(target)[0],
                                       opening=self.views(target)[1])
                first = store.observe(session_id=PRIOR, equity=D("100000"),
                                      receipt=collision.receipt,
                                      expected_revision=genesis.revision,
                                      reconciled=True, marks_verified=True)
                state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                      expected_revision=first.revision,
                                      reconciled=True, marks_verified=True)
                self.assertEqual(state, target)
                close, opening = self.views(state)
                identity = dict(authority_id="c" * 64, account_digest="d" * 64,
                                generation=1)
                epoch = equity_epoch_snapshot(db, **identity)
                with patch.object(ledger, "_db", db):
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        before = tuple(db.iterdump())
                        changes = db.total_changes
                        for source in (A, E, "f" * 64):
                            view = replace(opening, source_receipt=source)
                            candidate = self.check(state=state, closing=close,
                                                   opening=view,
                                                   expected_opening_receipt=source)
                            self.assertEqual(candidate.opening_source_receipt, source)
                            def recheck():
                                return recheck_flat_opening_in_owner_transaction(
                                    db, book, ledger, close, view,
                                    expected_epoch=epoch, expected_candidate=candidate,
                                    calendar=self.calendar,
                                    expected_calendar_sha256=self.calendar.sha256,
                                    expected_venue_mic="XNYS", next_session=NEXT,
                                    expected_final_mark_receipt=B,
                                    expected_opening_receipt=source,
                                    expected_policy_receipt=state.policy_receipt,
                                    **identity)
                            if source in (A, E):
                                with self.assertRaisesRegex(
                                        ValueError, "FLAT_ROLLOVER_RETAINED_OPENING_RECEIPT"):
                                    recheck()
                            else:
                                self.assertEqual(recheck(), candidate)
                            self.assertEqual(tuple(db.iterdump()), before)
                            self.assertEqual(db.total_changes, changes)
                            self.assertTrue(db.in_transaction)
                    finally:
                        db.execute("ROLLBACK")
                self.assertEqual(store.snapshot(), state)

    def test_two_store_recheck_rejects_unsettled_terminal_fills(self):
        # Ledger-only offsetting BUY/SELL fills can leave the same apparent
        # cash, no open orders and no positions. That is not settlement.
        with tempfile.TemporaryDirectory() as folder:
            with closing_db(OfflineReservations(Path(folder) / "book.db",
                                                session_id=PRIOR)) as book, closing_db(
                    OrderLedger(Path(folder) / "ledger.db", session_id=PRIOR)) as ledger:
                store = SessionEquityCheckpoint(book._db)
                initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                      expected_revision=initial.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                def recheck():
                    return recheck_flat_opening_on_book(
                        book, close, opening, expected_candidate=candidate,
                        calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                        expected_venue_mic="XNYS", next_session=NEXT,
                        expected_final_mark_receipt=B, expected_opening_receipt=E,
                        expected_policy_receipt=state.policy_receipt, ledger=ledger)

                self.assertEqual(recheck(), candidate)
                now = at(27, 10)
                buy_id, sell_id = "a" * 64, "b" * 64
                ledger.create(buy_id, symbol="SPY", side="BUY", qty=1,
                              limit_price=D("100"), stop_price=D("99"), now=now)
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_EXPOSURE_UNSUPPORTED"):
                    recheck()
                ledger.mark_sent(buy_id, now=now)
                ledger.mark_acked(buy_id, "venue-buy", now=now)
                ledger.record_fill(buy_id, "buy-fill", 1, D("100"),
                                   occurred_at=now, now=now)
                ledger.create(sell_id, symbol="SPY", side="SELL", qty=1,
                              limit_price=D("100"), now=now)
                ledger.mark_sent(sell_id, now=now)
                ledger.mark_acked(sell_id, "venue-sell", now=now)
                ledger.record_fill(sell_id, "sell-fill", 1, D("100"),
                                   occurred_at=now, now=now)
                self.assertEqual(ledger.open_orders(), ())
                self.assertEqual(book.snapshot(), close.book)
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_SETTLEMENT_MISMATCH"):
                    recheck()
                self.assertEqual(store.snapshot(), state)

                # Apply matching synthetic accounting receipts (no venue calls).
                book.reserve_buy(buy_id, PaperAccount(
                    D("100000"), D("100000"), D("100000"), D(0), PRIOR),
                    BuyProposal("SPY", D(1), D("100"), D("99")), reconciled=True)
                book.record_hypothetical_fill(buy_id, "buy-fill", 1, D("100"))
                book.record_hypothetical_sell("sell-fill", "SPY", 1, D("100"))
                self.assertEqual(book.snapshot(), close.book)
                self.assertEqual(recheck(), candidate)
                # Economically equal but differently identified receipts fail.
                with ledger._write():
                    ledger._db.execute("UPDATE order_fills SET fill_id='wrong' "
                                       "WHERE fill_id='sell-fill'")
                with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_SETTLEMENT_MISMATCH"):
                    recheck()
                self.assertEqual(store.snapshot(), state)

    def test_two_store_recheck_locks_both_and_rejects_wrong_session(self):
        with tempfile.TemporaryDirectory() as folder:
            book_path, ledger_path = Path(folder) / "book.db", Path(folder) / "ledger.db"
            with closing_db(OfflineReservations(book_path, session_id=PRIOR)) as book, closing_db(
                    OrderLedger(ledger_path, session_id=PRIOR)) as ledger:
                store = SessionEquityCheckpoint(book._db)
                initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                      expected_revision=initial.revision,
                                      reconciled=True, marks_verified=True)
                close, opening = self.views(state)
                candidate = self.check(state=state, closing=close, opening=opening)
                def recheck(actual_ledger):
                    return recheck_flat_opening_on_book(
                        book, close, opening, expected_candidate=candidate,
                        calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                        expected_venue_mic="XNYS", next_session=NEXT,
                        expected_final_mark_receipt=B, expected_opening_receipt=E,
                        expected_policy_receipt=state.policy_receipt, ledger=actual_ledger)
                verify = ledger._verify
                with closing_db(sqlite3.connect(book_path, timeout=0,
                                               isolation_level=None)) as book_writer, closing_db(
                        sqlite3.connect(ledger_path, timeout=0,
                                        isolation_level=None)) as ledger_writer:
                    def verify_locked():
                        for writer in (book_writer, ledger_writer):
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                writer.execute("BEGIN IMMEDIATE")
                        return verify()
                    with patch.object(ledger, "_verify", side_effect=verify_locked):
                        self.assertEqual(recheck(ledger), candidate)
                    for writer in (book_writer, ledger_writer):
                        writer.execute("BEGIN IMMEDIATE")
                        writer.execute("ROLLBACK")
                with closing_db(OrderLedger(Path(folder) / "other.db",
                                            session_id=NEXT)) as other:
                    with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_LEDGER_SESSION_MISMATCH"):
                        recheck(other)
                self.assertEqual(store.snapshot(), state)

    def test_two_store_recheck_rejects_post_close_ledger_history(self):
        # Flat balances and terminal status cannot establish the prior close
        # if the durable ledger has activity after the pinned close instant.
        # All operations below are local ledger records, not venue dispatch.
        for case in ("exact_close", "late_rejection", "hidden_late_event"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                with closing_db(OfflineReservations(Path(folder) / "book.db",
                                                    session_id=PRIOR)) as book, closing_db(
                        OrderLedger(Path(folder) / "ledger.db", session_id=PRIOR)) as ledger:
                    store = SessionEquityCheckpoint(book._db)
                    initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                    state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                          expected_revision=initial.revision,
                                          reconciled=True, marks_verified=True)
                    close, opening = self.views(state)
                    candidate = self.check(state=state, closing=close, opening=opening)
                    order_id = "d" * 64
                    ledger.create(order_id, symbol="SPY", side="BUY", qty=1,
                                  limit_price=D("100"), stop_price=D("99"), now=at(27, 10))
                    cutoff = close.as_of.astimezone(timezone.utc)
                    late = cutoff.replace(microsecond=1)
                    if case == "hidden_late_event":
                        # Current ledger allows an asserted event time to go
                        # backwards. The final row alone hides the late SENT.
                        ledger.mark_sent(order_id, now=late)
                    ledger.mark_rejected(order_id, "synthetic rejection",
                                         now=late if case == "late_rejection" else cutoff)
                    self.assertEqual(ledger.open_orders(), ())
                    self.assertEqual(book.snapshot(), close.book)

                    def recheck():
                        return recheck_flat_opening_on_book(
                            book, close, opening, expected_candidate=candidate,
                            calendar=self.calendar,
                            expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt, ledger=ledger)

                    if case == "exact_close":
                        self.assertEqual(recheck(), candidate)
                    else:
                        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_POST_CLOSE_ACTIVITY"):
                            recheck()
                    self.assertEqual(store.snapshot(), state)
                    self.assertEqual(book.snapshot(), close.book)

    def test_two_store_recheck_rejects_unbound_terminal_buy_intents(self):
        # Cancellation releases all cash, so snapshots and fill sets alone
        # cannot distinguish a matching terminal lifecycle from an orphan.
        for case in ("matching", "orphan", "quantity", "limit", "stop", "side"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                with closing_db(OfflineReservations(Path(folder) / "book.db",
                                                    session_id=PRIOR)) as book, closing_db(
                        OrderLedger(Path(folder) / "ledger.db", session_id=PRIOR)) as ledger:
                    store = SessionEquityCheckpoint(book._db)
                    initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                    state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                          expected_revision=initial.revision,
                                          reconciled=True, marks_verified=True)
                    close, opening = self.views(state)
                    candidate = self.check(state=state, closing=close, opening=opening)
                    ident = "a" * 64
                    book.reserve_buy(ident, PaperAccount(
                        D("100000"), D("100000"), D("100000"), D(0), PRIOR),
                        BuyProposal("SPY", D(1), D("100"), D("99")), reconciled=True)
                    book.cancel_remaining(ident)
                    if case != "orphan":
                        now = at(27, 10)
                        ledger.create(ident, symbol="SPY",
                                      side="SELL" if case == "side" else "BUY",
                                      qty=2 if case == "quantity" else 1,
                                      limit_price=D("101") if case == "limit" else D("100"),
                                      stop_price=None if case == "side" else (
                                          D("98") if case == "stop" else D("99")),
                                      now=now)
                        ledger.mark_rejected(ident, "synthetic rejection", now=now)
                    self.assertEqual(book.snapshot(), close.book)
                    self.assertEqual(ledger.open_orders(), ())

                    def recheck():
                        return recheck_flat_opening_on_book(
                            book, close, opening, expected_candidate=candidate,
                            calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt, ledger=ledger)

                    if case == "matching":
                        self.assertEqual(recheck(), candidate)
                    else:
                        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_BUY_INTENT_MISMATCH"):
                            recheck()
                    self.assertEqual(store.snapshot(), state)
                    self.assertEqual(book.snapshot(), close.book)

    def test_two_store_recheck_rejects_unbound_dispatched_zero_fill_buys(self):
        # Local ledger events only. A rejection before dispatch is valid
        # without a reservation, unlike terminal history after dispatch.
        for case in ("local_reject", "sent_reject", "acked_reject",
                     "expired", "sent_cancelled", "local_cancelled", "bound_expired"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                with closing_db(OfflineReservations(Path(folder) / "book.db",
                                                    session_id=PRIOR)) as book, closing_db(
                        OrderLedger(Path(folder) / "ledger.db", session_id=PRIOR)) as ledger:
                    store = SessionEquityCheckpoint(book._db)
                    initial = store.bootstrap(PRIOR, D("100000"), A, proven_new_book=True)
                    state = store.observe(session_id=PRIOR, equity=D("100000"), receipt=B,
                                          expected_revision=initial.revision,
                                          reconciled=True, marks_verified=True)
                    close, opening = self.views(state)
                    candidate = self.check(state=state, closing=close, opening=opening)
                    ident, now = "c" * 64, at(27, 10)
                    if case == "bound_expired":
                        book.reserve_buy(ident, PaperAccount(
                            D("100000"), D("100000"), D("100000"), D(0), PRIOR),
                            BuyProposal("SPY", D(1), D("100"), D("99")), reconciled=True)
                        book.cancel_remaining(ident)
                    ledger.create(ident, symbol="SPY", side="BUY", qty=1,
                                  limit_price=D("100"), stop_price=D("99"), now=now)
                    if case not in ("local_reject", "local_cancelled"):
                        ledger.mark_sent(ident, now=now)
                    if case in ("acked_reject", "expired", "bound_expired"):
                        ledger.mark_acked(ident, "venue-buy", now=now)
                    if case in ("expired", "bound_expired"):
                        ledger.mark_expired(ident, now=now)
                    elif case == "sent_cancelled":
                        ledger.mark_cancelled(ident, now=now, confirmed_absent=True)
                    elif case == "local_cancelled":
                        ledger.request_cancel(ident, now=now)
                    else:
                        ledger.mark_rejected(ident, "synthetic rejection", now=now)
                    before = tuple(ledger._db.iterdump())
                    self.assertEqual(ledger.open_orders(), ())
                    self.assertEqual(book.snapshot(), close.book)

                    def recheck():
                        return recheck_flat_opening_on_book(
                            book, close, opening, expected_candidate=candidate,
                            calendar=self.calendar,
                            expected_calendar_sha256=self.calendar.sha256,
                            expected_venue_mic="XNYS", next_session=NEXT,
                            expected_final_mark_receipt=B, expected_opening_receipt=E,
                            expected_policy_receipt=state.policy_receipt, ledger=ledger)

                    if case in ("local_reject", "bound_expired"):
                        self.assertEqual(recheck(), candidate)
                    else:
                        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_BUY_INTENT_MISMATCH"):
                            recheck()
                    self.assertEqual(tuple(ledger._db.iterdump()), before)
                    self.assertEqual(store.snapshot(), state)
                    self.assertEqual(book.snapshot(), close.book)
