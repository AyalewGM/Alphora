"""Actual checkpoint and risk guard with synthetic non-genesis book views."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
import hashlib
import sqlite3
import tempfile
from pathlib import Path
import unittest

from alphora.paper_config import PaperRiskConfig
from alphora.reservations import PaperBookSnapshot
from alphora.risk import BuyProposal, PaperAccount, validate_buy
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import equity_epoch_snapshot
from alphora.session_risk_binding import revalidate_session_risk_binding


def receipt(s):
    return hashlib.sha256(s.encode("ascii")).hexdigest()


class SessionRiskBindingTests(unittest.TestCase):
    identity = dict(authority_id="a"*64, account_digest="b"*64, generation=1)

    def setup_checkpoint(self, closes):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = sqlite3.connect(Path(tmp.name)/"equity.sqlite", isolation_level=None)
        self.addCleanup(db.close)
        store = SessionEquityCheckpoint(db)
        store.bootstrap("2026-11-02", D("100000"), receipt("genesis"), proven_new_book=True)
        for i, close in enumerate(closes):
            old = self.mark(store, close, f"close-{i}")
            nxt = (date.fromisoformat(old.session_id)+timedelta(days=1)).isoformat()
            store.rollover(previous_session=old.session_id, next_session=nxt,
                           opening_equity=D(close), opening_receipt=receipt(f"open-{i}"),
                           expected_revision=old.revision, reconciled=True,
                           zero_pending=True, verified_calendar=True)
        db.execute("BEGIN IMMEDIATE")
        return db, store

    def mark(self, store, value, label):
        old = store.snapshot()
        return store.observe(session_id=old.session_id, equity=D(value),
                             receipt=receipt(label), expected_revision=old.revision,
                             reconciled=True, marks_verified=True)

    def views(self, s):
        cash = s.last_equity
        return (PaperBookSnapshot(cash=cash, reserved_cash=D(0), available_cash=cash,
                                  positions=(), pending=(), halted=s.halted,
                                  session_id=s.session_id, session_open_equity=s.opening_equity,
                                  realized_pnl=cash-D("100000")),
                PaperAccount(cash, s.opening_equity, cash, cash-s.opening_equity,
                             s.session_id, s.halted))

    def bind(self, db, view, book, account, **overrides):
        s = view.state
        args = dict(self.identity, book=book, account=account,
                    effective_policy=s.policy.risk_policy(),
                    expected_policy_receipt=s.policy_receipt,
                    expected_mark_receipt=s.last_mark_receipt)
        args.update(overrides)
        return revalidate_session_risk_binding(db, view, **args)

    def test_actual_risk_gate_agrees_with_nongenesis_checkpoint(self):
        for closes, marks in [
            (["105000"], ["102900.01", "102900.00", "102000", "105000"]),
            (["98500", "97000", "95600", "95000"],
             ["93100.01", "93100.00", "93099.99", "95000"]),
        ]:
            with self.subTest(opening=closes[-1]):
                db, store = self.setup_checkpoint(closes)
                for i, value in enumerate(marks):
                    state = self.mark(store, value, f"mark-{i}")
                    view = equity_epoch_snapshot(db, **self.identity)
                    book, account = self.views(state)
                    with localcontext() as ctx:
                        ctx.prec = 3
                        self.assertEqual(self.bind(db, view, book, account), view)
                    decision = validate_buy(account, BuyProposal("SPY", D(1), D(50), D(49)),
                                            expected_session_id=state.session_id,
                                            policy=state.policy.risk_policy())
                    self.assertEqual(decision.permitted, i == 0)
                    self.assertEqual(state.halted, i != 0)
                    if i:
                        self.assertEqual(decision.reason, "DAILY_LOSS_HALT")
                    with self.assertRaisesRegex(ValueError, "SESSION_RISK_OPENING_MISMATCH"):
                        self.bind(db, view, book, replace(account, session_open_equity=D("100000")))
                db.commit()
                self.assertTrue(store.snapshot().halted)

    def test_stale_and_inconsistent_inputs_are_rejected(self):
        db, store = self.setup_checkpoint(["105000"])
        above = self.mark(store, "102900.01", "above")
        old = equity_epoch_snapshot(db, **self.identity)
        state = self.mark(store, "102899.99", "fee")
        current = equity_epoch_snapshot(db, **self.identity)
        book, account = self.views(state)
        self.assertTrue(state.halted)
        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH_SNAPSHOT"):
            self.bind(db, old, book, account)
        for reason, b, a, overrides in [
            ("MARK", book, account, {"expected_mark_receipt": above.last_mark_receipt}),
            ("POLICY", book, account, {"expected_policy_receipt": receipt("wrong")}),
            ("POLICY", book, account, {"effective_policy": PaperRiskConfig(daily_loss_fraction=D(".01")).risk_policy()}),
            ("ACCOUNT", book, replace(account, cash=account.cash-D(".01")), {}),
            ("PNL", book, replace(account, day_pnl=account.day_pnl+D(".01")), {}),
            ("HALT", book, replace(account, halted=False), {}),
            ("HALT", replace(book, halted=False), account, {}),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, f"SESSION_RISK_{reason}_MISMATCH"):
                    self.bind(db, current, b, a, **overrides)
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
        self.assertEqual(self.bind(db, current, book, account), current)
        db.commit()
        self.assertTrue(store.snapshot().halted)


    def test_marked_buy_binding_uses_actual_held_and_pending_snapshot(self):
        from alphora.reservations import OfflineReservations
        from alphora.session_risk_binding import (canonical_mark_vector_receipt,
                                                  revalidate_marked_buy_inputs)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        book = OfflineReservations(Path(tmp.name)/"book.sqlite", session_id="2026-11-02")
        self.addCleanup(book.close)
        initial = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), "2026-11-02")
        book.reserve_buy("held", initial, BuyProposal("SPY", D(120), D(50), D(49)),
                         reconciled=True)
        book.reserve_buy("working", initial, BuyProposal("SPY", D(60), D(50), D(49)),
                         reconciled=True)
        book.record_hypothetical_fill("held", "fill", 120, D(50))
        snap = book.snapshot()
        db, store = self.setup_checkpoint([])
        observed_at = "2026-11-02T15:00:00Z"
        source_receipt = receipt("held-mark")
        old = store.snapshot()
        state = store.observe(session_id=old.session_id, equity=D("100120"),
                              receipt=canonical_mark_vector_receipt(
                                  session_id=old.session_id, observed_at=observed_at,
                                  source_receipt=source_receipt, marks={"SPY": D(51)}),
                              expected_revision=old.revision, reconciled=True,
                              marks_verified=True)
        current = equity_epoch_snapshot(db, **self.identity)
        account = PaperAccount(D("100120"), D("100000"), D("94000"),
                               D(120), state.session_id)
        proposal = BuyProposal("SPY", D(16), D(51), D(50), D(9180), D(3060))

        def check(b=snap, a=account, p=proposal, marks=None):
            return revalidate_marked_buy_inputs(
                db, current, **self.identity, book=b, account=a, proposal=p,
                marks={"SPY": D(51)} if marks is None else marks,
                observed_at=observed_at,
                evaluated_at=datetime.fromisoformat("2026-11-02T15:00:00+00:00"),
                source_receipt=source_receipt,
                effective_policy=state.policy.risk_policy(),
                expected_policy_receipt=state.policy_receipt,
                expected_mark_receipt=state.last_mark_receipt)

        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(check(), current)
        self.assertTrue(validate_buy(account, proposal,
                                     expected_session_id=state.session_id).permitted)
        self.assertFalse(validate_buy(account, replace(proposal, quantity=D(17)),
                                      expected_session_id=state.session_id).permitted)
        for p in (replace(proposal, existing_instrument_value=D(9120)),
                  replace(proposal, pending_included_value=D(3000))):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH"):
                check(p=p)
        for marks in ({}, {"SPY": D(50)}, {"SPY": D("NaN")}):
            with self.assertRaises(ValueError):
                check(marks=marks)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_BOOK_EXPOSURE_MISMATCH"):
            check(b=replace(snap, reserved_cash=D(2999)))
        self.assertEqual(book.snapshot(), snap)
        db.rollback()


    def test_offsetting_marks_cannot_reuse_durable_vector_receipt(self):
        from alphora.session_risk_binding import (canonical_mark_vector_receipt,
                                                  revalidate_marked_buy_inputs)
        db, store = self.setup_checkpoint([])
        old = store.snapshot()
        session_id = old.session_id
        observed_at = "2026-11-02T15:00:00Z"
        source = receipt("synthetic-vector-source")
        marks = {"A": D(50), "B": D(50)}
        def digest(vector, when=observed_at, origin=source, session=session_id):
            return canonical_mark_vector_receipt(
                session_id=session, observed_at=when, source_receipt=origin,
                marks=vector)
        committed = digest(marks)
        self.assertEqual(committed, digest({"B": D("50.00"), "A": D("50.0")}))
        for vector in ({"A": D(40), "B": D(60)}, {"A": D(50)}, 
                       {"A": D(50), "B": D(50), "C": D(1)}):
            self.assertNotEqual(committed, digest(vector))
        self.assertNotEqual(committed, digest(marks, "2026-11-02T15:00:01Z"))
        self.assertNotEqual(committed, digest(marks, origin=receipt("other")))
        self.assertNotEqual(committed, digest(marks, session="2026-11-03"))
        state = store.observe(session_id=session_id, equity=D(100000),
                              receipt=committed, expected_revision=old.revision,
                              reconciled=True, marks_verified=True)
        view = equity_epoch_snapshot(db, **self.identity)
        book = PaperBookSnapshot(cash=D(90000), reserved_cash=D(0),
                                 available_cash=D(90000),
                                 positions=(("A", 100, D(5000)), ("B", 100, D(5000))),
                                 pending=(), halted=False, session_id=session_id,
                                 session_open_equity=D(100000), realized_pnl=D(0))
        account = PaperAccount(D(100000), D(100000), D(90000), D(0), session_id)
        genuine = BuyProposal("A", D(110), D(50), D(49), D(5000), D(0))
        altered = replace(genuine, existing_instrument_value=D(4000))
        evaluated = datetime.fromisoformat("2026-11-02T15:00:00+00:00")
        def check(vector, proposal, when=observed_at, origin=source, as_of=evaluated):
            return revalidate_marked_buy_inputs(
                db, view, **self.identity, book=book, account=account,
                marks=vector, proposal=proposal, observed_at=when,
                evaluated_at=as_of, source_receipt=origin, effective_policy=state.policy.risk_policy(),
                expected_policy_receipt=state.policy_receipt,
                expected_mark_receipt=committed)
        self.assertEqual(check(marks, genuine), view)
        self.assertEqual(check(marks, genuine, as_of=evaluated + timedelta(seconds=5)), view)
        for as_of in (evaluated + timedelta(seconds=5, microseconds=1),
                      evaluated - timedelta(microseconds=1)):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_NOT_FRESH"):
                check(marks, genuine, as_of=as_of)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_SESSION_MISMATCH"):
            check(marks, genuine, as_of=evaluated + timedelta(days=1))
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_TIME_REQUIRED"):
            check(marks, genuine, as_of=evaluated.replace(tzinfo=None))
        self.assertFalse(validate_buy(account, genuine, expected_session_id=session_id).permitted)
        self.assertTrue(validate_buy(account, altered, expected_session_id=session_id).permitted)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_VECTOR_MISMATCH"):
            check({"A": D(40), "B": D(60)}, altered)
        # Force a mutation of the original input after digest verification
        # but before exposure reconstruction. The same aggregate equity
        # cannot legitimize understated instrument exposure in this window.
        from unittest.mock import patch
        from alphora.session_risk_binding import _require_fresh_mark_vector
        mutable_marks = marks.copy()
        def mutate_after_digest(**kwargs):
            _require_fresh_mark_vector(**kwargs)
            mutable_marks.update({"A": D(40), "B": D(60)})
        with patch("alphora.session_risk_binding._require_fresh_mark_vector",
                   side_effect=mutate_after_digest):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH"):
                check(mutable_marks, altered)
        self.assertEqual(mutable_marks, {"A": D(40), "B": D(60)})
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_VECTOR_MISMATCH"):
            check(marks, genuine, when="2026-11-02T15:00:01Z")
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_VECTOR_MISMATCH"):
            check(marks, genuine, origin=receipt("other"))
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), view)
        db.rollback()

    def test_mark_freshness_requires_same_exchange_date_and_aware_clock(self):
        from alphora.session_risk_binding import _require_fresh_mark_vector

        # Midnight in New York, not UTC: even a one-second-old prior-session
        # observation cannot become evidence for a new exchange date.
        observed = "2026-11-03T04:59:59Z"
        instant = datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc)
        for session in ("2026-11-02", "2026-11-03"):
            with self.subTest(session=session):
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_SESSION_MISMATCH"):
                    _require_fresh_mark_vector(session_id=session, observed_at=observed,
                                               evaluated_at=instant)
        for as_of in (None, "2026-11-03T05:00:00Z", instant.replace(tzinfo=None)):
            with self.subTest(as_of=as_of):
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_TIME_REQUIRED"):
                    _require_fresh_mark_vector(session_id="2026-11-03",
                                               observed_at="2026-11-03T05:00:00Z",
                                               evaluated_at=as_of)
        # A timezone-aware clock in another timezone is equivalent.
        _require_fresh_mark_vector(session_id="2026-11-03",
                                   observed_at="2026-11-03T05:00:00Z",
                                   evaluated_at=instant.astimezone(
                                       timezone(timedelta(hours=-5))))

    def test_committed_loss_observation_survives_rejected_speculative_admission(self):
        """Checkpoint transaction contract, not a production OMS admission test."""
        from alphora.session_risk_binding import canonical_mark_vector_receipt

        for closes, above, breach in [
            (["105000"], "102900.01", "102900.00"),
            (["98500", "97000", "95600", "95000"], "93100.01", "93100.00"),
        ]:
            with self.subTest(opening=closes[-1]):
                db, store = self.setup_checkpoint(closes)
                before = self.mark(store, above, "pre-breach")
                db.execute("CREATE TABLE speculative_admission (id TEXT PRIMARY KEY)")
                db.commit()
                path = db.execute("PRAGMA database_list").fetchone()[2]
                source = receipt("verified-loss-fixture")
                mark_receipt = canonical_mark_vector_receipt(
                    session_id=before.session_id,
                    observed_at=before.session_id + "T15:00:00Z",
                    source_receipt=source, marks={"SPY": D(50)})
                args = dict(session_id=before.session_id, equity=D(breach),
                            receipt=mark_receipt, expected_revision=before.revision,
                            reconciled=True, marks_verified=True)

                def assert_buy_denied(state):
                    _book, account = self.views(state)
                    decision = validate_buy(
                        account, BuyProposal("SPY", D(1), D(50), D(49)),
                        expected_session_id=state.session_id,
                        policy=state.policy.risk_policy())
                    self.assertFalse(decision.permitted)
                    self.assertEqual(decision.reason, "DAILY_LOSS_HALT")

                # Negative control: joining a speculative admission transaction
                # discards a valid loss observation when that transaction rolls
                # back. This is deliberately NOT the required owner protocol.
                db.execute("BEGIN IMMEDIATE")
                tentative = store.observe(**args)
                self.assertTrue(tentative.halted)
                assert_buy_denied(tentative)
                db.rollback()
                self.assertEqual(store.snapshot(), before)
                self.assertFalse(store.snapshot().halted)

                # Required ordering: durable observation first, separate
                # speculative admission transaction second. The future owner
                # must revalidate the committed revision/guard before admitting.
                committed = store.observe(**args)
                self.assertTrue(committed.halted)
                self.assertFalse(db.in_transaction)
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO speculative_admission VALUES ('trial')")
                view = equity_epoch_snapshot(db, **self.identity)
                book, account = self.views(committed)
                self.assertEqual(self.bind(db, view, book, account), view)
                assert_buy_denied(committed)
                db.rollback()

                # Reopen the physical store and retry the exact receipt; no
                # speculative effects, no duplicate observation, no halt reset.
                reopened = sqlite3.connect(path, isolation_level=None)
                try:
                    recovered = SessionEquityCheckpoint(reopened)
                    self.assertEqual(recovered.snapshot(), committed)
                    self.assertEqual(reopened.execute(
                        "SELECT count(*) FROM speculative_admission").fetchone()[0], 0)
                    self.assertEqual(recovered.observe(**args), committed)
                    rebound = self.mark(recovered, closes[-1], "rebound-after-reject")
                    self.assertTrue(rebound.halted)
                    assert_buy_denied(rebound)
                finally:
                    reopened.close()

    def test_paper_cost_budget_rounds_up_from_pinned_settings(self):
        from decimal import ROUND_HALF_EVEN
        from alphora.session_risk_binding import derive_paper_round_trip_costs

        for stop, bps, adverse in (
                ("45.01", "0", "0.00"),
                ("45.01", "0.01", "0.01"),
                ("50", "1", "0.01"),
                ("50", "2", "0.01"),
                ("50", "2.00000001", "0.02"),
                ("50", "37", "0.19"),
                ("0.01", "9999.99999999", "0.01")):
            with self.subTest(stop=stop, bps=bps):
                with localcontext() as ctx:
                    ctx.prec = 3
                    result = derive_paper_round_trip_costs(stop_price=D(stop),
                        fee_per_order=D("0.37"), slippage_bps=D(bps))
                self.assertEqual(result, dict(fee_budget=D("0.37"),
                    exit_fee_budget=D("0.37"), exit_slippage_per_share=D(adverse)))
                # Match the venue's SELL price rounding at the stop mark,
                # not at an arbitrary future mark below the stop.
                with localcontext() as ctx:
                    ctx.prec = 50
                    adjusted = (D(stop) * (1 - D(bps) / D(10000))).quantize(
                        D("0.01"), rounding=ROUND_HALF_EVEN)
                    self.assertGreaterEqual(result["exit_slippage_per_share"],
                                            D(stop) - adjusted)
        valid = dict(stop_price=D(50), fee_per_order=D(0), slippage_bps=D(0))
        for name, values in (
                ("stop_price", (None, D(0), D("0.001"), D("NaN"))),
                ("fee_per_order", (None, D("-0.01"), D("0.001"), D("Infinity"))),
                ("slippage_bps", (None, 0, "0", D(-1), D(10000),
                                  D("0.000000001"), D("NaN"), D("Infinity")))):
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, "SESSION_RISK_EXECUTION_COST_POLICY_INVALID"):
                        derive_paper_round_trip_costs(**(valid | {name: value}))

    def test_clock_sampling_preserves_main_only_topology_across_transactions(self):
        from alphora.session_risk_binding import _sample_admission_clock

        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE sibling_fixture (value INTEGER)")
        now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        topology = tuple(db.execute("PRAGMA database_list"))
        self.assertEqual([row[1] for row in topology], ["main"])
        for finish in (db.commit, db.rollback, db.commit):
            db.execute("BEGIN IMMEDIATE")
            for _ in range(2):
                self.assertEqual(_sample_admission_clock(db, lambda: now), now)
                self.assertEqual(tuple(db.execute("PRAGMA database_list")), topology)
            finish()
            self.assertEqual(tuple(db.execute("PRAGMA database_list")), topology)

        # Newly initialized TEMP is still a detectable change, not silently
        # normalized away. Rollback removes the object but not TEMP itself;
        # the main-only financial owner must discard/quarantine this connection.
        db.execute("BEGIN IMMEDIATE")
        def initialize_temp():
            db.execute("CREATE TEMP TABLE clock_temp (value INTEGER)")
            return now
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_ADMISSION_CONTEXT_CHANGED"):
            _sample_admission_clock(db, initialize_temp)
        db.rollback()
        self.assertEqual(db.execute(
            "SELECT count(*) FROM temp.sqlite_schema WHERE name = 'clock_temp'"
        ).fetchone()[0], 0)
        self.assertIn("temp", [row[1] for row in db.execute("PRAGMA database_list")])

    def test_real_book_pending_exposure_and_checkpoint_share_main_connection(self):
        """Actual book/checkpoint seam, not a shared OMS authorization test."""
        from alphora.reservations import OfflineReservations
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_risk_binding import (
            canonical_mark_vector_receipt, revalidate_admission_marked_buy_inputs)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "book.sqlite"
        session = "2026-11-02"
        day = date.fromisoformat(session)
        opening = datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)
        closing = opening + timedelta(hours=6, minutes=30)
        published = opening - timedelta(days=1)
        now = opening + timedelta(minutes=30)
        observed = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        calendar = inspect_session_calendar(
            (VenueDay(day, "REGULAR", opening, closing, published),),
            venue_mic="XNYS", start=day, end=day, source="synthetic",
            revision="v1", license_claim="synthetic", as_of=published)
        marks = {"SPY": D(50)}
        source = receipt("real-book-pending-mark-fixture")
        digest = canonical_mark_vector_receipt(session_id=session,
            observed_at=observed, source_receipt=source, marks=marks)

        book = OfflineReservations(path, session_id=session)
        try:
            db = book._db
            store = SessionEquityCheckpoint(db)
            store.bootstrap(session, D(100000), receipt("fresh-book-fixture"),
                            proven_new_book=True)
            account = PaperAccount(D(100000), D(100000), D(100000), D(0), session)
            initial = BuyProposal("SPY", D(100), D(40), D(39))
            reserved = book.reserve_buy("pending-fixture", account, initial,
                                        reconciled=True)
            self.assertEqual(reserved.reserved_cash, D(4000))
            self.assertEqual(reserved.pending,
                             (("pending-fixture", "SPY", 100, D(4000)),))
            store.observe(session_id=session, equity=D(100000), receipt=digest,
                          expected_revision=store.snapshot().revision,
                          reconciled=True, marks_verified=True)
        finally:
            book.close()

        # Reconstruct actual durable book views after reopening, not a
        # fabricated PaperBookSnapshot. No additional reservation is made.
        for _ in range(2):
            book = OfflineReservations(path, session_id=session)
            try:
                db = book._db
                topology = tuple(db.execute("PRAGMA database_list"))
                self.assertEqual([row[1] for row in topology], ["main"])
                for finish in (db.commit, db.rollback):
                    db.execute("BEGIN IMMEDIATE")
                    snap = book._snapshot()
                    self.assertEqual(snap, reserved)
                    self.assertEqual(snap.available_cash, D(96000))
                    checkpoint = equity_epoch_snapshot(db, **self.identity)
                    proposal = BuyProposal("SPY", D(100), D(50), D(49),
                                           D(5000), D(5000))
                    args = dict(self.identity, book=snap, account=account,
                        marks=marks, proposal=proposal, source_receipt=source,
                        effective_policy=checkpoint.state.policy.risk_policy(),
                        expected_policy_receipt=checkpoint.state.policy_receipt,
                        expected_mark_receipt=digest, fee_budget=D(0),
                        exit_fee_budget=D(0), exit_slippage_per_share=D(0))
                    def compare(**overrides):
                        return revalidate_admission_marked_buy_inputs(
                            db, checkpoint, calendar=calendar,
                            expected_calendar_sha256=calendar.sha256,
                            expected_venue_mic="XNYS", read_clock=lambda: now,
                            observed_at=observed, **(args | overrides))
                    changes = db.total_changes
                    self.assertEqual(compare(), checkpoint)
                    with self.assertRaisesRegex(ValueError,
                            "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
                        compare(fee_budget=D("0.01"))
                    # Reserved notional is $4k but current marked pending
                    # exposure is $5k; using reserved cash as exposure fails.
                    with self.assertRaisesRegex(ValueError,
                            "SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH"):
                        compare(proposal=replace(proposal,
                            existing_instrument_value=D(4000),
                            pending_included_value=D(4000)))
                    self.assertEqual(book._snapshot(), snap)
                    self.assertEqual(equity_epoch_snapshot(db, **self.identity),
                                     checkpoint)
                    self.assertEqual(db.total_changes, changes)
                    self.assertEqual(tuple(db.execute("PRAGMA database_list")),
                                     topology)
                    finish()
                self.assertEqual(book.snapshot(), reserved)
            finally:
                book.close()

        # A competing reservation can change pending exposure without
        # changing cash or the equity history. Reconstruct under the owner
        # transaction; never accept the detached pre-reservation snapshot.
        from alphora.session_risk_binding import (
            canonical_paper_buy_cost_intent_receipt,
            revalidate_locked_book_enrolled_buy_inputs)

        book = OfflineReservations(path, session_id=session)
        self.addCleanup(book.close)
        competitor = OfflineReservations(path, session_id=session)
        self.addCleanup(competitor.close)
        db = book._db
        stale = book.snapshot()
        proposal = BuyProposal("SPY", D(100), D(50), D(49), D(5000), D(5000))
        pinned = dict(order_id=receipt("next-order"), enrollment_digest=receipt("cost-policy"),
                      fee_per_order=D(0), slippage_bps=D(0))
        def locked_compare(p, **overrides):
            checkpoint = equity_epoch_snapshot(db, **self.identity)
            cost_pin = canonical_paper_buy_cost_intent_receipt(
                expected=checkpoint, proposal=p, **pinned)
            args = dict(self.identity, reservation_book=book, account=account,
                marks=marks, proposal=p, source_receipt=source,
                effective_policy=checkpoint.state.policy.risk_policy(),
                expected_policy_receipt=checkpoint.state.policy_receipt,
                expected_mark_receipt=digest, calendar=calendar,
                expected_calendar_sha256=calendar.sha256, expected_venue_mic="XNYS",
                read_clock=lambda: now, observed_at=observed,
                expected_cost_intent_receipt=cost_pin, **pinned)
            return revalidate_locked_book_enrolled_buy_inputs(
                db, checkpoint, **(args | overrides))

        # Exercise contention against the actual book API, not merely a
        # second connection's BEGIN statement. The contender must not
        # persist any reservation while the owner holds the write lock.
        competitor._db.execute("PRAGMA busy_timeout=0")
        db.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(locked_compare(proposal),
                             equity_epoch_snapshot(db, **self.identity))
            with self.assertRaises(sqlite3.OperationalError) as blocked:
                competitor.reserve_buy("competing-fixture", account, proposal,
                                       reconciled=True)
            self.assertEqual(blocked.exception.sqlite_errorcode,
                             sqlite3.SQLITE_BUSY)
            self.assertFalse(competitor._db.in_transaction)
            self.assertEqual(book._snapshot(), stale)
            self.assertEqual(locked_compare(proposal),
                             equity_epoch_snapshot(db, **self.identity))
        finally:
            db.rollback()
        self.assertEqual(competitor.snapshot(), stale)

        # Negative ownership control: a deferred WAL reader is NOT the
        # financial owner even though in_transaction and repeated comparisons
        # can both succeed. A real competing reservation can commit while the
        # reader still sees the old state; its attempted write upgrade must
        # fail. Roll back and discard this evidence before reacquiring.
        db.execute("BEGIN")
        try:
            before = equity_epoch_snapshot(db, **self.identity)
            self.assertEqual(locked_compare(proposal), before)
            committed = competitor.reserve_buy("competing-fixture", account,
                                               proposal, reconciled=True)
            self.assertEqual(book._snapshot(), stale)
            self.assertEqual(locked_compare(proposal), before)
            self.assertTrue(db.in_transaction)
            with self.assertRaises(sqlite3.OperationalError) as upgrade:
                db.execute("UPDATE book_meta SET value=value WHERE key='cash'")
            self.assertEqual(upgrade.exception.sqlite_errorcode,
                             sqlite3.SQLITE_BUSY_SNAPSHOT)
        finally:
            db.rollback()
        self.assertEqual(committed.reserved_cash, D(9000))
        self.assertEqual(committed.cash, stale.cash)
        for finish in (db.commit, db.rollback):
            db.execute("BEGIN IMMEDIATE")
            try:
                self.assertEqual(book._snapshot(), committed)
                before = equity_epoch_snapshot(db, **self.identity)
                changes = db.total_changes
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_DETACHED_BOOK_OVERRIDE"):
                    locked_compare(proposal, book=stale)
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_LOCKED_BOOK_REQUIRED"):
                    locked_compare(proposal, reservation_book=competitor)
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH"):
                    locked_compare(proposal)
                extra = BuyProposal("SPY", D(1), D(50), D(49), D(10000), D(10000))
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
                    locked_compare(extra)
                self.assertEqual(equity_epoch_snapshot(db, **self.identity), before)
                self.assertEqual(book._snapshot(), committed)
                self.assertEqual(db.total_changes, changes)
            finally:
                finish()
        competitor.begin_reconciliation()
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_BOOK_GUARDED"):
                locked_compare(proposal)
        finally:
            db.rollback()

    def test_admission_window_rechecks_clock_and_pinned_calendar(self):
        from alphora.research.session_calendar import (VenueDay, VenueHalt,
                                                        inspect_session_calendar)
        from alphora.session_risk_binding import (canonical_mark_vector_receipt,
            require_admission_mark_window, revalidate_admission_marked_buy_inputs)

        db, store = self.setup_checkpoint([])
        session = "2026-11-02"
        day = date.fromisoformat(session)
        opening = datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)
        closing = opening + timedelta(hours=6, minutes=30)
        published = opening - timedelta(days=1)
        def calendar_for(record, as_of=published):
            return inspect_session_calendar((record,), venue_mic="XNYS",
                start=day, end=day, source="synthetic", revision="v1",
                license_claim="synthetic", as_of=as_of)
        record = VenueDay(day, "REGULAR", opening, closing, published)
        calendar = calendar_for(record)
        observed = "2026-11-02T15:00:00Z"
        mark_time = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        source = receipt("admission-clock-fixture")
        marks = {"SPY": D(50), "QQQ": D(50)}
        digest = canonical_mark_vector_receipt(session_id=session,
            observed_at=observed, source_receipt=source, marks=marks)
        state = store.observe(session_id=session, equity=D(100000), receipt=digest,
            expected_revision=store.snapshot().revision, reconciled=True, marks_verified=True)
        current = equity_epoch_snapshot(db, **self.identity)
        book, account = self.views(state)
        args = dict(self.identity, book=book, account=account, marks=marks,
            proposal=BuyProposal("SPY", D(1), D(50), D(49)),
            fee_budget=D(0), exit_fee_budget=D(0), exit_slippage_per_share=D(0),
            source_receipt=source, effective_policy=state.policy.risk_policy(),
            expected_policy_receipt=state.policy_receipt, expected_mark_receipt=digest)
        def check(times, **overrides):
            return revalidate_admission_marked_buy_inputs(db, current, calendar=calendar,
                expected_calendar_sha256=calendar.sha256, expected_venue_mic="XNYS",
                read_clock=iter(times).__next__, observed_at=observed, **(args | overrides))
        topology = tuple(db.execute("PRAGMA database_list"))
        self.assertEqual([row[1] for row in topology], ["main"])
        self.assertEqual(check([mark_time, mark_time + timedelta(seconds=5)]), current)
        self.assertEqual(tuple(db.execute("PRAGMA database_list")), topology)
        # A low limit does not make the new working quantity's marked
        # exposure smaller. The pure risk gate passes this limit notional,
        # while the admission comparison must veto the prospective pending
        # exposure. Exactly 10% remains valid at this comparison seam.
        below_mark = BuyProposal("SPY", D(200), D(40), D(39))
        self.assertEqual(check([mark_time, mark_time], proposal=below_mark), current)
        # A one-cent fee at the exact marked cap must not be omitted.
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
            check([mark_time, mark_time], proposal=below_mark, fee_budget=D("0.01"))
        one_less = replace(below_mark, quantity=D(199))
        for fee in (D("49.99"), D("50.00")):
            self.assertEqual(check([mark_time, mark_time], proposal=one_less,
                                   fee_budget=fee), current)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
            check([mark_time, mark_time], proposal=one_less, fee_budget=D("50.01"))
        for invalid in (None, 0, "0", D("-0.01"), D("0.001"), D("NaN"), D("Infinity")):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_FEE_INVALID"):
                check([mark_time, mark_time], fee_budget=invalid)
        over = replace(below_mark, quantity=D(201))
        self.assertTrue(validate_buy(account, over, expected_session_id=session).permitted)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
            check([mark_time, mark_time], proposal=over)
        # Above-market limits retain their higher notional floor.
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_EXCEEDED"):
            check([mark_time, mark_time], proposal=BuyProposal("SPY", D(167), D(60), D(59)))
        for qty in (D("1.5"), D(0), D("NaN")):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXPOSURE_INVALID"):
                check([mark_time, mark_time], proposal=replace(below_mark, quantity=qty))
        # Planned risk includes the new fee even when exposure is well below cap.
        risk_boundary = BuyProposal("SPY", D(100), D(50), D("45.01"))
        for fee in (D("0.99"), D("1.00")):
            self.assertEqual(check([mark_time, mark_time], proposal=risk_boundary,
                                   fee_budget=fee), current)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_TRADE_RISK_EXCEEDED"):
            check([mark_time, mark_time], proposal=risk_boundary, fee_budget=D("1.01"))
        # An entry fee and an exit fee are distinct obligations. Adverse
        # exit slippage is per share, so one cent on 100 shares adds $1.
        for entry_fee, exit_fee, slip in ((D("0.49"), D("0.50"), D(0)),
                (D("0.50"), D("0.50"), D(0)), (D(0), D(0), D("0.01"))):
            self.assertEqual(check([mark_time, mark_time], proposal=risk_boundary,
                fee_budget=entry_fee, exit_fee_budget=exit_fee,
                exit_slippage_per_share=slip), current)
        for entry_fee, exit_fee, slip in ((D("0.50"), D("0.51"), D(0)),
                (D("0.01"), D(0), D("0.01")), (D(1), D(0), D("0.01"))):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_TRADE_RISK_EXCEEDED"):
                check([mark_time, mark_time], proposal=risk_boundary,
                    fee_budget=entry_fee, exit_fee_budget=exit_fee,
                    exit_slippage_per_share=slip)
        for name in ("exit_fee_budget", "exit_slippage_per_share"):
            for invalid in (None, 0, "0", D("-0.01"), D("0.001"), D("NaN"), D("Infinity")):
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXIT_COST_INVALID"):
                    check([mark_time, mark_time], **{name: invalid})
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_EXIT_COST_INVALID"):
            check([mark_time, mark_time], exit_slippage_per_share=D(50))
        for stop in (D(0), D(50), D(51), D("49.001"), D("NaN")):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_STOP_INVALID"):
                check([mark_time, mark_time], proposal=replace(args["proposal"], stop_price=stop))
        # The owner must derive the budgets from the enrolled simulator, not
        # accept a zero-cost estimate from a request. A fractional-cent
        # adjustment is rounded up; the fee is charged once per order.
        from alphora.session_risk_binding import derive_paper_round_trip_costs
        derived = derive_paper_round_trip_costs(stop_price=risk_boundary.stop_price,
            fee_per_order=D("0.01"), slippage_bps=D("0.01"))
        self.assertEqual(derived, dict(fee_budget=D("0.01"), exit_fee_budget=D("0.01"),
                                       exit_slippage_per_share=D("0.01")))
        self.assertEqual(check([mark_time, mark_time], proposal=risk_boundary), current)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_TRADE_RISK_EXCEEDED"):
            check([mark_time, mark_time], proposal=risk_boundary, **derived)
        # Owner-pinned cost intent: the actual locked checkpoint is used,
        # but enrollment and receipt pins are synthetic in this fixture.
        from alphora.session_risk_binding import (
            canonical_paper_buy_cost_intent_receipt,
            revalidate_enrolled_admission_marked_buy_inputs)
        pinned = dict(order_id=receipt("buy-id"),
                      enrollment_digest=receipt("enrolled-cost-settings"),
                      fee_per_order=D("0.01"), slippage_bps=D("0.01"))
        def pin(p, **changes):
            return canonical_paper_buy_cost_intent_receipt(
                expected=current, proposal=p, **(pinned | changes))
        base = {k: v for k, v in args.items() if k not in
                ("fee_budget", "exit_fee_budget", "exit_slippage_per_share")}
        def enrolled(p, expected_pin, **changes):
            return revalidate_enrolled_admission_marked_buy_inputs(
                db, current, calendar=calendar,
                expected_calendar_sha256=calendar.sha256, expected_venue_mic="XNYS",
                read_clock=iter([mark_time, mark_time]).__next__, observed_at=observed,
                expected_cost_intent_receipt=expected_pin,
                **(base | pinned | {"proposal": p} | changes))
        small = args["proposal"]
        fixed = pin(small)
        self.assertEqual(fixed, pin(replace(small, price=D("50.00")),
                                    fee_per_order=D("0.010"),
                                    slippage_bps=D("0.0100")))
        self.assertEqual(enrolled(small, fixed), current)
        for p, changes in (
                (replace(small, quantity=D(2)), {}),
                (replace(small, stop_price=D("48.99")), {}),
                (replace(small, price=D("50.01")), {}),
                (replace(small, symbol="QQQ"), {}),
                (small, {"order_id": receipt("other-order")}),
                (small, {"enrollment_digest": receipt("other-enrollment")}),
                (small, {"fee_per_order": D(0)}),
                (small, {"slippage_bps": D(0)})):
            with self.subTest(proposal=p, changes=changes):
                with self.assertRaisesRegex(ValueError, "SESSION_RISK_COST_INTENT_MISMATCH"):
                    enrolled(p, fixed, **changes)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_RAW_COST_OVERRIDE"):
            enrolled(small, fixed, fee_budget=D(0))
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_TRADE_RISK_EXCEEDED"):
            enrolled(risk_boundary, pin(risk_boundary))
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
        # A concentrated legacy holding can leave very little cash even
        # with unchanged marked equity. A pending QQQ hold reduces free
        # cash further; a new SPY order must not spend that reserved cash.
        cash_book = replace(book, cash=D(100), reserved_cash=D(49),
                            available_cash=D(51), positions=(("QQQ", 1998, D(99900)),),
                            pending=(("working-qqq", "QQQ", 1, D(49)),))
        cash_account = replace(account, cash=D(100))
        for fee in (D("0.99"), D("1.00")):
            self.assertEqual(check([mark_time, mark_time], book=cash_book,
                                   account=cash_account, fee_budget=fee), current)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROSPECTIVE_CASH_EXCEEDED"):
            check([mark_time, mark_time], book=cash_book, account=cash_account,
                  fee_budget=D("1.01"))
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
        late = mark_time + timedelta(seconds=5, microseconds=1)
        for times in ([late], [mark_time, late]):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_NOT_FRESH"):
                check(times)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_CLOCK_REGRESSION"):
            check([mark_time + timedelta(seconds=1), mark_time])
        def window(cal, instant, *, pin=None, venue="XNYS"):
            require_admission_mark_window(calendar=cal,
                expected_calendar_sha256=cal.sha256 if pin is None else pin,
                expected_venue_mic=venue, session_id=session,
                observed_at=instant.strftime("%Y-%m-%dT%H:%M:%SZ"),
                evaluated_at=instant)
        window(calendar, opening)
        for instant in (opening - timedelta(seconds=1), closing):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_OUTSIDE_SESSION"):
                window(calendar, instant)
        early_close = opening + timedelta(hours=3, minutes=30)
        early = calendar_for(replace(record, kind="EARLY_CLOSE", closes_at=early_close))
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_OUTSIDE_SESSION"):
            window(early, early_close)
        closed = calendar_for(VenueDay(day, "CLOSED", None, None, published, "HOLIDAY"))
        halted = calendar_for(replace(record, venue_halts=(
            VenueHalt(opening, opening + timedelta(minutes=1)),)))
        for cal in (closed, halted):
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_UNSUPPORTED_SESSION"):
                window(cal, mark_time)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_PIN_MISMATCH"):
            window(calendar, mark_time, pin="a"*64)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_PIN_MISMATCH"):
            window(calendar, mark_time, venue="XNAS")
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_INVALID"):
            window(replace(calendar, days=early.days), mark_time)
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_LOOKAHEAD"):
            window(calendar_for(record, mark_time + timedelta(seconds=1)), mark_time)
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
        db.commit()
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_ADMISSION_CONTEXT_REQUIRED"):
            check([mark_time, mark_time])

        # Exercise actual SQLite writer contention, not just two clock samples.
        # Nonblocking acquisition fails while another connection holds the lock;
        # retry after release with a deterministic clock advanced past freshness.
        path = db.execute("PRAGMA database_list").fetchone()[2]
        contender = sqlite3.connect(path, isolation_level=None, timeout=0)
        self.addCleanup(contender.close)
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                contender.execute("BEGIN IMMEDIATE")
            self.assertFalse(contender.in_transaction)
        finally:
            db.rollback()
        contender.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_MARK_NOT_FRESH"):
                revalidate_admission_marked_buy_inputs(
                    contender, current, calendar=calendar,
                    expected_calendar_sha256=calendar.sha256,
                    expected_venue_mic="XNYS", read_clock=lambda: late,
                    observed_at=observed, **args)
            # A newer owner-supplied pin must invalidate the previously valid
            # calendar, even if its trading hours are identical.
            revised = inspect_session_calendar(
                (record,), venue_mic="XNYS", start=day, end=day,
                source="synthetic", revision="v2", license_claim="synthetic",
                as_of=published)
            self.assertNotEqual(revised.sha256, calendar.sha256)
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_CALENDAR_PIN_MISMATCH"):
                revalidate_admission_marked_buy_inputs(
                    contender, current, calendar=calendar,
                    expected_calendar_sha256=revised.sha256,
                    expected_venue_mic="XNYS", read_clock=lambda: mark_time,
                    observed_at=observed, **args)
            self.assertEqual(equity_epoch_snapshot(contender, **self.identity), current)
        finally:
            contender.rollback()
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)

        # Reentrant callbacks can change state on the same connection even
        # while other financial writers are excluded by BEGIN IMMEDIATE.
        def check_callback(callback, *, at=2):
            samples = iter((1, 2))
            def clock():
                if next(samples) == at:
                    callback()
                return mark_time
            return revalidate_admission_marked_buy_inputs(
                db, current, calendar=calendar,
                expected_calendar_sha256=calendar.sha256, expected_venue_mic="XNYS",
                read_clock=clock, observed_at=observed, **args)

        db.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_ADMISSION_CONTEXT_REQUIRED"):
            check_callback(db.commit)
        self.assertFalse(db.in_transaction)
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)

        db.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH_SNAPSHOT"):
            check_callback(lambda: self.mark(store, "100000", "reentrant-same-equity"))
        self.assertNotEqual(equity_epoch_snapshot(db, **self.identity), current)
        db.rollback()
        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)

        # A callback can replace the transaction while leaving the equity
        # checkpoint unchanged. A competing financial writer can commit in
        # that gap. Exercise both clock samples and both transaction endings.
        db.execute("CREATE TABLE sibling_fixture (value INTEGER NOT NULL)")
        db.execute("INSERT INTO sibling_fixture VALUES (0)")
        def replace_transaction(end):
            end()
            contender.execute("UPDATE sibling_fixture SET value = value + 1")
            db.execute("BEGIN IMMEDIATE")

        for at in (1, 2):
            for end in (db.commit, db.rollback):
                with self.subTest(clock_sample=at, end=end.__name__):
                    before = db.execute("SELECT value FROM sibling_fixture").fetchone()[0]
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        with self.assertRaisesRegex(ValueError,
                                                    "SESSION_RISK_ADMISSION_CONTEXT_CHANGED"):
                            check_callback(lambda: replace_transaction(end), at=at)
                        self.assertTrue(db.in_transaction)
                        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
                        self.assertEqual(db.execute("SELECT value FROM sibling_fixture")
                                         .fetchone()[0], before + 1)
                    finally:
                        db.rollback()

        # Same-connection sibling DML need not change the checkpoint either.
        before = db.execute("SELECT value FROM sibling_fixture").fetchone()[0]
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "SESSION_RISK_ADMISSION_CONTEXT_CHANGED"):
                check_callback(lambda: db.execute("UPDATE sibling_fixture SET value = 99"))
            self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
        finally:
            db.rollback()
        self.assertEqual(db.execute("SELECT value FROM sibling_fixture").fetchone()[0], before)

        # DDL does not increment total_changes. A persistent or TEMP
        # trigger could otherwise alter subsequent owner writes despite
        # matching checkpoint and continuous savepoint.
        for at in (1, 2):
            for schema, ddl in (
                    ("main", "CREATE TRIGGER clock_ddl AFTER UPDATE ON sibling_fixture "
                             "BEGIN INSERT INTO sibling_fixture VALUES (777); END"),
                    ("temp", "CREATE TEMP TRIGGER clock_ddl AFTER UPDATE ON main.sibling_fixture "
                             "BEGIN INSERT INTO sibling_fixture VALUES (777); END")):
                with self.subTest(clock_sample=at, schema=schema):
                    db.execute("BEGIN IMMEDIATE")
                    changes = db.total_changes
                    try:
                        with self.assertRaisesRegex(ValueError,
                                                    "SESSION_RISK_ADMISSION_CONTEXT_CHANGED"):
                            check_callback(lambda: db.execute(ddl), at=at)
                        self.assertEqual(db.total_changes, changes)
                        self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
                        self.assertEqual(db.execute(
                            f"SELECT count(*) FROM {schema}.sqlite_schema "
                            "WHERE name = 'clock_ddl'").fetchone()[0], 1)
                    finally:
                        db.rollback()
                    self.assertEqual(db.execute(
                        f"SELECT count(*) FROM {schema}.sqlite_schema "
                        "WHERE name = 'clock_ddl'").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT value FROM sibling_fixture")
                                     .fetchone()[0], before)

        # Preserve a genuine new loss observation even though the old
        # prospective admission comparison is rejected.
        db.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH_SNAPSHOT"):
            check_callback(lambda: self.mark(store, "98000", "reentrant-daily-loss"))
        self.assertTrue(store.snapshot().halted)
        db.commit()
        reopened = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(reopened.close)
        self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)

    def test_admission_comparison_rejects_committed_loss_halt_after_rebound(self):
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_risk_binding import (canonical_mark_vector_receipt,
            revalidate_admission_marked_buy_inputs)

        for closes, observations in [
            (["105000"], ["102900.01", "102900.00", "102000", "105000"]),
            (["98500", "97000", "95600", "95000"],
             ["93100.01", "93100.00", "93099.99", "95000"]),
        ]:
            with self.subTest(opening_equity=closes[-1]):
                db, store = self.setup_checkpoint(closes)
                db.commit()
                session = store.snapshot().session_id
                day = date.fromisoformat(session)
                opening = datetime(day.year, day.month, day.day, 14, 30,
                                   tzinfo=timezone.utc)
                closing = opening + timedelta(hours=6, minutes=30)
                published = opening - timedelta(days=1)
                calendar = inspect_session_calendar(
                    (VenueDay(day, "REGULAR", opening, closing, published),),
                    venue_mic="XNYS", start=day, end=day, source="synthetic",
                    revision="v1", license_claim="synthetic", as_of=published)
                marks = {"SPY": D(50)}
                proposal = BuyProposal("SPY", D(1), D(50), D(49))
                for i, equity in enumerate(observations):
                    instant = opening + timedelta(minutes=30, seconds=i)
                    observed = instant.strftime("%Y-%m-%dT%H:%M:%SZ")
                    source = receipt(f"loss-admission-{session}-{i}")
                    digest = canonical_mark_vector_receipt(
                        session_id=session, observed_at=observed,
                        source_receipt=source, marks=marks)
                    state = store.observe(
                        session_id=session, equity=D(equity), receipt=digest,
                        expected_revision=store.snapshot().revision,
                        reconciled=True, marks_verified=True)
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(state.halted, i != 0)
                    book, account = self.views(state)
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        view = equity_epoch_snapshot(db, **self.identity)
                        # Reconciliation still needs to compare matching halted
                        # snapshots, unlike prospective BUY admission.
                        self.assertEqual(self.bind(db, view, book, account), view)
                        def check():
                            return revalidate_admission_marked_buy_inputs(
                                db, view, **self.identity, calendar=calendar,
                                expected_calendar_sha256=calendar.sha256,
                                expected_venue_mic="XNYS",
                                read_clock=lambda: instant, observed_at=observed,
                                fee_budget=D(0), exit_fee_budget=D(0),
                                exit_slippage_per_share=D(0), book=book, account=account,
                                marks=marks, proposal=proposal, source_receipt=source,
                                effective_policy=state.policy.risk_policy(),
                                expected_policy_receipt=state.policy_receipt,
                                expected_mark_receipt=digest)
                        if i == 0:
                            self.assertEqual(check(), view)
                        else:
                            with self.assertRaisesRegex(ValueError,
                                                        "SESSION_RISK_DAILY_LOSS_HALT"):
                                check()
                        self.assertEqual(equity_epoch_snapshot(db, **self.identity), view)
                    finally:
                        db.rollback()
                    self.assertEqual(store.snapshot(), state)
