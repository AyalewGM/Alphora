"""Offline forward-paper runner: single-session containment and safety."""
import tempfile
import unittest
from itertools import repeat
from datetime import date, datetime, timezone
from decimal import Decimal as D, localcontext
from pathlib import Path

from alphora.broker.paper import PaperBrokerAdapter
from alphora.orders import OrderLedger
from alphora.research.backtest import Bar
from alphora.reservations import OfflineReservations, PaperBookSnapshot
from alphora.runner import PaperSessionRunner, SessionDay, SessionSignal


def mt(day):
    return datetime(2026, 11, day, 21, 0, tzinfo=timezone.utc)


def bar(day, o, h, l, c, vol=1000):
    return Bar(date(2026, 11, day), D(o), D(h), D(l), D(c), vol)


def day(n, close, signals=None, extra=()):
    bars = {"SPY": bar(n, close, close, close, close)}
    bars.update(dict(extra))
    return SessionDay(f"2026-11-0{n}", mt(n), bars, signals or {})


WATCH = SessionSignal("WATCHLIST", "VERIFIED")
SKIP = SessionSignal("IGNORED", "VERIFIED")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.book = OfflineReservations(root / "book.sqlite",
                                        session_id="2026-11-02")
        self.ledger = OrderLedger(root / "orders.sqlite",
                                  session_id="2026-11-02")
        self.venue = PaperBrokerAdapter()
        self.runner = PaperSessionRunner(
            book=self.book, ledger=self.ledger, adapter=self.venue,
            take_profit_pct=D("50"))

    def tearDown(self):
        self.book.close()
        self.ledger.close()
        self.tmp.cleanup()

    def test_reconciliation_owner_isolates_prearm_and_post_startup_context(self):
        from dataclasses import replace
        from decimal import Overflow, ROUND_DOWN
        from unittest.mock import patch
        from alphora.risk import BuyProposal, PaperAccount

        # Use actual book, ledger, observation and guard writes. A low
        # caller precision or exponent limit must not defeat prearm.
        for hostile_exponent in (False, True):
            for expected, stage in (("CLEAN", 0), ("WARN", 0),
                                    ("FATAL", 1), ("FATAL", 2)):
                with self.subTest(exponent=hostile_exponent, status=expected,
                                  stage=stage), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    book = OfflineReservations(root / "book.sqlite",
                                               session_id="2026-11-02")
                    ledger = OrderLedger(root / "orders.sqlite",
                                         session_id="2026-11-02")
                    try:
                        venue = PaperBrokerAdapter()
                        runner = PaperSessionRunner(book=book, ledger=ledger,
                                                    adapter=venue)
                        if expected != "CLEAN":
                            book.reserve_buy("a" * 64, PaperAccount(
                                D("100000"), D("100000"), D("100000"), D(0),
                                "2026-11-02"), BuyProposal(
                                    "SPY", D("10"), D("50"), D("48")),
                                reconciled=True)
                        before = book.snapshot()
                        pristine = venue.account_snapshot()
                        mismatch = replace(pristine, reserved_cash=D("0.02"),
                                           available_cash=D("99999.98"))
                        checks = []
                        actions = []

                        def observe():
                            checks.append(book.reconciliation_guarded())
                            if stage and len(checks) >= stage:
                                return mismatch
                            return pristine

                        def startup(token):
                            self.assertTrue(book.reconciliation_guarded())
                            actions.append(token)
                            # No new intents or venue mutation are needed
                            # to exercise the post-startup observation.

                        with patch.object(venue, "account_snapshot",
                                          side_effect=observe), \
                             patch.object(venue, "dispatch",
                                          side_effect=AssertionError("dispatch")) as dispatch:
                            with localcontext() as ctx:
                                ctx.prec = 2
                                ctx.rounding = ROUND_DOWN
                                if hostile_exponent:
                                    ctx.Emax = 2
                                    ctx.traps[Overflow] = True
                                settings = (ctx.prec, ctx.rounding, ctx.Emax,
                                            dict(ctx.traps), dict(ctx.flags))
                                result = runner._reconcile_observed(
                                    at=mt(2), require_owner=True,
                                    startup_action=startup)
                                self.assertEqual(
                                    (ctx.prec, ctx.rounding, ctx.Emax,
                                     dict(ctx.traps), dict(ctx.flags)), settings)
                            dispatch.assert_not_called()
                        self.assertEqual(result.status, expected)
                        self.assertEqual(checks, [True] if stage == 1 else [True, True])
                        self.assertEqual(len(actions), 0 if stage == 1 else 1)
                        self.assertEqual(ledger.orders(), ())
                        reopened = OfflineReservations(root / "book.sqlite",
                                                       session_id="2026-11-02",
                                                       storage_mode="reopen")
                        try:
                            after = reopened.snapshot()
                            self.assertEqual(after.cash, before.cash)
                            self.assertEqual(after.pending, before.pending)
                            self.assertEqual(after.positions, before.positions)
                            self.assertEqual(after.halted, expected == "FATAL")
                            self.assertEqual(reopened.reconciliation_guarded(),
                                             expected == "FATAL")
                            if expected == "FATAL":
                                self.assertIsNone(reopened.begin_reconciliation())
                        finally:
                            reopened.close()
                    finally:
                        ledger.close()
                        book.close()

    def test_startup_settlement_under_hostile_context_preserves_accepted_fill(self):
        """Exercise real paper startup advance/sync, not an inert callback."""
        from dataclasses import replace
        from datetime import timedelta
        from decimal import Overflow, ROUND_DOWN
        from unittest.mock import patch
        from alphora.decision import EntryPlan
        from alphora.reconcile import reconcile
        from alphora.risk import BuyProposal, PaperAccount

        for outcome in ("CLEAN", "FATAL", "INTERRUPTED"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                book_path, ledger_path = root / "book.sqlite", root / "orders.sqlite"
                book = OfflineReservations(book_path, session_id="2026-11-02")
                ledger = OrderLedger(ledger_path, session_id="2026-11-02")
                try:
                    venue = PaperBrokerAdapter()
                    runner = PaperSessionRunner(book=book, ledger=ledger,
                                                adapter=venue)
                    key = "a" * 64
                    now = mt(2)
                    earlier = now - timedelta(seconds=1)
                    account = PaperAccount(D("100000"), D("100000"),
                                           D("100000"), D(0), "2026-11-02")
                    plan = EntryPlan(True, "PAPER_BUY_ALLOWED",
                                     BuyProposal("SPY", D("100"), D("50"), D("48")),
                                     key)
                    accepted = runner._mgr.execute_entry(
                        plan, account,
                        recon=reconcile(book, ledger, venue, at=earlier),
                        now=earlier, reconciled=True)
                    self.assertEqual(accepted.status, "ACKED")
                    self.assertEqual(book.snapshot().reserved_cash, D("5000"))
                    self.assertEqual(ledger.fills(key), ())
                    original_snapshot = venue.account_snapshot
                    original_finish = book.finish_reconciliation
                    settled = []
                    verdicts = []

                    def startup(token):
                        self.assertTrue(book.reconciliation_guarded())
                        events = runner._mgr.advance(
                            {"SPY": D("49.51")}, at=now,
                            _reconciliation_token=token)
                        self.assertEqual(len(events), 1)
                        runner._mgr.sync(now=now, _reconciliation_token=token)
                        self.assertTrue(book.reconciliation_guarded())
                        self.assertEqual(ledger.get(key).status, "FILLED")
                        self.assertEqual(book.snapshot().cash, D("95049"))
                        settled.append(True)

                    def observe():
                        actual = original_snapshot()
                        if settled and outcome != "CLEAN":
                            return replace(actual, reserved_cash=D("0.02"),
                                           available_cash=D("95048.98"))
                        return actual

                    def finish(token, *, fatal):
                        verdicts.append(fatal)
                        if outcome == "INTERRUPTED" and fatal:
                            raise OSError("injected final publication interruption")
                        return original_finish(token, fatal=fatal)

                    with patch.object(venue, "account_snapshot", side_effect=observe), \
                         patch.object(book, "finish_reconciliation", side_effect=finish), \
                         patch.object(venue, "dispatch",
                                      side_effect=AssertionError("new dispatch")) as dispatch:
                        with localcontext() as ctx:
                            ctx.prec = 2
                            ctx.rounding = ROUND_DOWN
                            ctx.Emax = 2
                            ctx.traps[Overflow] = True
                            settings = (ctx.prec, ctx.rounding, ctx.Emax,
                                        dict(ctx.traps), dict(ctx.flags))
                            if outcome == "INTERRUPTED":
                                with self.assertRaisesRegex(OSError, "publication interruption"):
                                    runner._reconcile_observed(
                                        at=now, require_owner=True, startup_action=startup)
                            else:
                                result = runner._reconcile_observed(
                                    at=now, require_owner=True, startup_action=startup)
                                self.assertEqual(result.status, outcome)
                            self.assertEqual(
                                (ctx.prec, ctx.rounding, ctx.Emax,
                                 dict(ctx.traps), dict(ctx.flags)), settings)
                        dispatch.assert_not_called()
                    self.assertEqual(settled, [True])
                    self.assertEqual(verdicts, [outcome != "CLEAN"])
                    original_fills = ledger.fills(key)
                    self.assertEqual(len(original_fills), 1)
                    self.assertEqual(original_fills[0].qty, 100)
                    self.assertEqual(original_fills[0].price, D("49.51"))
                    self.assertEqual(book.reconciliation_guarded(), outcome != "CLEAN")
                finally:
                    ledger.close()
                    book.close()

                # Cold-reopen both local financial stores. The accepted fill
                # must survive even if final FATAL publication was interrupted.
                reopened = OfflineReservations(book_path, session_id="2026-11-02",
                                               storage_mode="reopen")
                reopened_ledger = OrderLedger(ledger_path, session_id="2026-11-02")
                try:
                    snap = reopened.snapshot()
                    self.assertEqual(snap.cash, D("95049"))
                    self.assertEqual(snap.positions, (("SPY", 100, D("4951")),))
                    self.assertEqual(snap.reserved_cash, D(0))
                    self.assertEqual(snap.pending, ())
                    self.assertEqual(reopened_ledger.fills(key), original_fills)
                    self.assertEqual(reopened_ledger.get(key).status, "FILLED")
                    self.assertEqual(snap.halted, outcome != "CLEAN")
                    fresh = PaperSessionRunner(book=reopened, ledger=reopened_ledger,
                                               adapter=venue)
                    if outcome != "CLEAN":
                        self.assertIsNone(reopened.begin_reconciliation())
                        self.assertTrue(fresh._fatal_recon_seen)
                    else:
                        self.assertEqual(fresh._mgr.sync(now=now), ())
                        self.assertEqual(reopened.snapshot(), snap)
                        self.assertEqual(reopened_ledger.fills(key), original_fills)
                finally:
                    reopened_ledger.close()
                    reopened.close()

    def test_failed_begin_publication_latches_warm_runner(self):
        from unittest.mock import patch

        # Model a failed publication before a durable CHECKING token exists.
        # Removal of the transient failure must not restore this runner's
        # permission to create a new simulated position.
        with patch.object(self.book, "begin_reconciliation",
                          side_effect=OSError("begin publication failed")):
            with self.assertRaisesRegex(OSError, "begin publication failed"):
                self.runner._reconcile_observed(at=mt(2), require_owner=True)
        self.assertTrue(self.runner._fatal_recon_seen)
        self.assertFalse(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch",
                          side_effect=AssertionError("unexpected dispatch")) as dispatch:
            report = self.runner.run((day(2, "50", {"SPY": WATCH}),)).days[0]
            dispatch.assert_not_called()
        self.assertIn("ENTRY_VETO:SPY:FATAL_RECONCILIATION", report.actions)
        self.assertTrue(self.runner._fatal_recon_seen)
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_failed_finish_publication_latches_warm_runner(self):
        from unittest.mock import patch

        # BEGIN and inspection execute normally; the final publication fails
        # before clearing the persisted CHECKING state.
        with patch.object(self.book, "finish_reconciliation",
                          side_effect=OSError("finish publication failed")):
            with self.assertRaisesRegex(OSError, "finish publication failed"):
                self.runner._reconcile_observed(at=mt(2), require_owner=True)
        self.assertTrue(self.runner._fatal_recon_seen)
        self.assertTrue(self.book.reconciliation_guarded())
        with patch.object(self.venue, "dispatch",
                          side_effect=AssertionError("unexpected dispatch")) as dispatch:
            report = self.runner.run((day(2, "50", {"SPY": WATCH}),)).days[0]
            dispatch.assert_not_called()
        self.assertIn("ENTRY_VETO:SPY:FATAL_RECONCILIATION", report.actions)
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.ledger.orders(), ())
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_invalid_reconciliation_never_releases_startup_guard(self):
        from dataclasses import replace
        from datetime import timedelta
        from unittest.mock import Mock, patch
        import alphora.runner as runner_mod
        from alphora.reconcile import Diff

        fatal = Diff("FATAL", "CASH_MISMATCH", "synthetic")
        warn = Diff("WARN", "CASH_DRIFT", "synthetic")
        for stage, changes in (
                (1, {"diffs": (fatal,)}),
                (1, {"status": "WARN", "diffs": (fatal,)}),
                (1, {"diffs": (warn,)}),
                (1, {"venue_cash": D("NaN")}),
                (1, {"venue_cash": D("99999.99")}),
                (2, {"venue_cash": D("99999.99")}),
                (1, {"venue_cash": D("97000"), "status": "WARN",
                     "diffs": (Diff("WARN", "LOST_ACK", "synthetic"),)}),
                (2, {"venue_cash": D("97000"), "status": "WARN",
                     "diffs": (Diff("WARN", "LOST_ACK", "synthetic"),)}),
                (1, {"open_order_count": -1}),
                (2, {"diffs": (fatal,)}),
                (2, {"status": "WARN", "diffs": (fatal,)}),
                (2, {"diffs": (warn,)}),
                (2, {"book_cash": D("Infinity")}),
                (2, {"open_order_count": True}),
                (1, {"status": "UNKNOWN"}),
                (1, {"session_id": "2026-11-03"}),
                (2, {"checked_at": mt(2) - timedelta(seconds=1)}),
                (2, {"status": "UNKNOWN"})):
            with self.subTest(stage=stage, changes=changes), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                book = OfflineReservations(root / "book.sqlite", session_id="2026-11-02")
                ledger = OrderLedger(root / "orders.sqlite", session_id="2026-11-02")
                try:
                    venue = PaperBrokerAdapter()
                    runner = PaperSessionRunner(book=book, ledger=ledger, adapter=venue)
                    original = runner_mod.reconcile
                    calls = []
                    def observe(*args, **kwargs):
                        result = original(*args, **kwargs)
                        calls.append(result)
                        return replace(result, **changes) if len(calls) == stage else result
                    action = Mock()
                    with patch.object(runner_mod, "reconcile", side_effect=observe), \
                            patch.object(book, "finish_reconciliation",
                                         wraps=book.finish_reconciliation) as finish:
                        with self.assertRaisesRegex(ValueError, "RECONCILIATION_VERDICT_UNVERIFIED"):
                            runner._reconcile_observed(at=mt(2), require_owner=True,
                                                       startup_action=action)
                        finish.assert_not_called()
                    self.assertEqual(len(calls), stage)
                    self.assertEqual(action.call_count, stage - 1)
                    self.assertTrue(runner._fatal_recon_seen)
                    reopened = OfflineReservations(root / "book.sqlite",
                                                   session_id="2026-11-02", storage_mode="reopen")
                    try:
                        self.assertTrue(reopened.reconciliation_guarded())
                        self.assertTrue(reopened.snapshot().halted)
                        self.assertEqual(reopened.snapshot().cash, D("100000"))
                        self.assertEqual(reopened.snapshot().pending, ())
                        self.assertEqual(ledger.orders(), ())
                    finally:
                        reopened.close()
                finally:
                    ledger.close()
                    book.close()

    def test_one_session_entry_then_cross_session_rejected_without_mutation(self):
        report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        d1, = report.days
        self.assertIn("ENTRY:SPY:ACKED", d1.actions)
        self.assertEqual(d1.positions, (("SPY", 200, D("10000")),))
        self.assertEqual(d1.cash, D("90000"))
        self.assertFalse(d1.halted)

        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        # Session rollover has no durable opening-equity/mark reconciliation.
        # Reject even a risk-reducing-looking quote rather than silently
        # reusing the first day's fixed $100k daily loss baseline.
        with self.assertRaisesRegex(ValueError, "SESSION_ROLLOVER_UNSUPPORTED"):
            self.runner.run((day(3, "40", {"SPY": WATCH}),))
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_orders)
        self.assertEqual(self.venue.positions(), before_venue)

    def test_future_day_at_first_call_and_batch_preflight_fail_before_mutations(self):
        before = self.book.snapshot()
        for supplied in (
            (day(3, "50", {"SPY": WATCH}),),
            (day(2, "50", {"SPY": WATCH}),
             day(3, "52", {"SPY": WATCH})),
        ):
            with self.subTest(n=len(supplied)):
                with self.assertRaisesRegex(ValueError, "SESSION_ROLLOVER_UNSUPPORTED"):
                    self.runner.run(supplied)
                self.assertEqual(self.book.snapshot(), before)
                self.assertEqual(self.ledger.orders(), ())
                self.assertEqual(self.venue.positions(), ())
        # Rejection must not poison a subsequent valid single-session run.
        self.assertIn("ENTRY:SPY:ACKED",
                      self.runner.run((day(2, "50", {"SPY": WATCH}),)).days[0].actions)

    def test_appreciated_holdings_count_at_current_mark_not_purchase_cost(self):
        # A $10k cost basis appreciates to a $16k marked exposure.
        # With $106k equity, the 10% instrument limit is $10,600:
        # another SPY BUY must not be authorized from the old cost basis.
        first = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertEqual(first.days[0].positions, (("SPY", 200, D("10000")),))
        original_orders = self.ledger.orders()
        # Fresh same-session runner may re-evaluate marks, but must not
        # accidentally trigger a take-profit SELL at 60% appreciation.
        runner = PaperSessionRunner(
            book=self.book, ledger=self.ledger, adapter=self.venue,
            take_profit_pct=D("100"),
        )
        later = runner.run((day(2, "80", {"SPY": WATCH}),))
        self.assertEqual(later.final_equity, D("106000"))
        self.assertIn("ENTRY_SKIP:SPY:INSTRUMENT_ALLOCATION_EXCEEDED",
                      later.days[0].actions)
        self.assertFalse(any(a.startswith("ENTRY:SPY:")
                             for a in later.days[0].actions))
        self.assertEqual(self.book.snapshot().positions,
                         (("SPY", 200, D("10000")),))
        self.assertEqual(self.ledger.orders(), original_orders)
        self.assertEqual(self.venue.open_orders(), ())

    def test_instrument_exposure_preserves_pending_reservation_cents(self):
        # Each working share contributes max(reserved value, marked shares).
        # At an $80 mark: max(9999.99, 80) + max(0.01, 80)
        # = $10,079.99. The tiny cent reservation must not hide the
        # second share's marked exposure, even at low Decimal precision.
        from alphora.runner import _marked_instrument_exposure
        snap = PaperBookSnapshot(
            cash=D("90000"), reserved_cash=D("10000"),
            available_cash=D("80000"),
            positions=(("SPY", 200, D("10000")),),
            pending=(("a", "SPY", 1, D("9999.99")),
                     ("b", "SPY", 1, D("0.01")),
                     ("c", "QQQ", 1, D("7.00"))),
            halted=False, session_id="2026-11-02",
        )
        for precision in (3, 6, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                held, pending = _marked_instrument_exposure(
                    snap, "SPY", D("80.00"))
                self.assertEqual(held, D("16000.00"))
                self.assertEqual(pending, D("10079.99"))
                # Adding held and pending under precision=3 would itself
                # round the result: assert the exact components separately.
        with self.assertRaisesRegex(ValueError, "INEXACT_PAPER_EXPOSURE"):
            _marked_instrument_exposure(snap, "SPY",
                                        D("0.123456789012345678901234567890123456789012345678901234567890"))

    def test_pending_buy_shares_use_higher_of_mark_and_reserved_limit(self):
        # Existing holdings alone mark to $8k. A still-working BUY for 25
        # more shares reserved at $50 has only $1,250 of cash reserved,
        # but would make $2,000 of marked shares at the new $80 quote.
        # Counting only reserved cash falsely reports $9,250 total
        # instrument exposure instead of a conservative $10,000.
        from alphora.runner import _marked_instrument_exposure
        snap = PaperBookSnapshot(
            cash=D("95000"), reserved_cash=D("1250"),
            available_cash=D("93750"),
            positions=(("SPY", 100, D("5000")),),
            pending=(("pending-buy", "SPY", 25, D("1250")),),
            halted=False, session_id="2026-11-02",
        )
        for precision in (3, 6, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                held, pending = _marked_instrument_exposure(
                    snap, "SPY", D("80.00"))
                self.assertEqual(held, D("8000.00"))
                self.assertEqual(pending, D("2000.00"))
                self.assertEqual(held + pending, D("10000.00"))
                # When a mark falls below the working limit, its greater
                # cash reservation remains counted for risk containment.
                low_held, low_pending = _marked_instrument_exposure(
                    snap, "SPY", D("40.00"))
                self.assertEqual(low_held, D("4000.00"))
                self.assertEqual(low_pending, D("1250.00"))

    def test_mixed_pending_reservations_must_not_net_against_mark(self):
        # At a $50 mark, one working order reserves $100 for one share,
        # another reserves $20 for one share. max(sum(reserves), sum(marks))
        # incorrectly nets these opposing deviations to $120 instead of
        # max($100, $50) + max($20, $50) = $150.
        from alphora.runner import _marked_instrument_exposure
        snap = PaperBookSnapshot(
            cash=D("100000"), reserved_cash=D("180"),
            available_cash=D("99820"),
            positions=(("SPY", 197, D("9850")),),
            pending=(("higher-limit", "SPY", 1, D("100.00")),
                     ("lower-limit", "SPY", 1, D("20.00")),
                     ("different-symbol", "QQQ", 3, D("60.00"))),
            halted=False, session_id="2026-11-02",
        )
        for precision in (3, 6, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                held, pending = _marked_instrument_exposure(
                    snap, "SPY", D("50.00"))
                self.assertEqual(held, D("9850.00"))
                self.assertEqual(pending, D("150.00"))
                self.assertEqual(held + pending, D("10000.00"))

    def test_ineligible_signal_is_skipped_not_dispatched(self):
        report = self.runner.run((day(2, "50", {"SPY": SKIP}),))
        self.assertIn("ENTRY_SKIP:SPY:SCANNER_NOT_ELIGIBLE",
                      report.days[0].actions)
        self.assertEqual(self.venue.open_orders(), ())
        self.assertEqual(self.book.snapshot().positions, ())

    def test_mark_limited_order_fills_same_day_and_nothing_lingers(self):
        report = self.runner.run((day(2, "60", {"SPY": WATCH}),))
        actions = report.days[0].actions
        self.assertIn("ENTRY:SPY:ACKED", actions)
        self.assertTrue(any(a.startswith("FILL:") for a in actions))
        self.assertEqual(self.venue.open_orders(), ())
        self.assertEqual(self.ledger.open_orders(), ())

    def test_recon_warn_does_not_block_but_fatal_state_surfaces(self):
        # A venue-side order unknown to the book makes recon FATAL: entries veto.
        from alphora.broker.base import DispatchRequest
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                            client_order_id="z" * 64)
        report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        d = report.days[0]
        # The rogue order expires during EOD cleanup, but the worst
        # observed reconciliation remains FATAL and the pause persists.
        self.assertEqual(d.recon_status, "FATAL")
        self.assertTrue(d.halted)
        self.assertTrue(self.book.snapshot().halted)
        self.assertTrue(any(a.startswith("ENTRY_VETO:SPY")
                            for a in d.actions), d.actions)

    def test_transient_fatal_halt_survives_sqlite_reopen(self):
        from alphora.broker.base import DispatchRequest
        self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                            client_order_id="z" * 64)
        first = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertEqual(first.days[0].recon_status, "FATAL")
        self.assertTrue(first.halted)
        original_orders = self.ledger.orders()
        self.book.close()
        self.book = OfflineReservations(
            Path(self.tmp.name) / "book.sqlite", session_id="2026-11-02")
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.ledger.orders(), original_orders)

    def test_startup_nonowner_never_inspects_or_advances_venue(self):
        from unittest.mock import patch
        root = Path(self.tmp.name)
        # Distinct SQLite connections and runner/manager instances, not
        # a stubbed begin_reconciliation() result. Preserve the existing
        # owner's token and the irreversible FATAL state.
        for fatal in (False, True):
            with self.subTest(fatal=fatal):
                token = self.book.begin_reconciliation()
                self.assertIsNotNone(token)
                if fatal:
                    self.assertTrue(self.book.finish_reconciliation(
                        token, fatal=True))
                before = self.book.snapshot()
                orders = self.ledger.orders()
                venue_orders = self.venue.open_orders()
                venue_positions = self.venue.positions()
                venue_account = self.venue.account_snapshot()
                other_book = OfflineReservations(
                    root / "book.sqlite", session_id="2026-11-02")
                other_ledger = OrderLedger(
                    root / "orders.sqlite", session_id="2026-11-02")
                try:
                    runner = PaperSessionRunner(
                        book=other_book, ledger=other_ledger, adapter=self.venue)
                    with patch("alphora.runner.reconcile",
                               side_effect=AssertionError("non-owner inspection")) as inspect, \
                         patch.object(runner._mgr, "advance",
                                      side_effect=AssertionError("non-owner advance")) as advance, \
                         patch.object(runner._mgr, "sync",
                                      side_effect=AssertionError("non-owner sync")) as sync, \
                         patch.object(runner._mgr, "expire_session",
                                      side_effect=AssertionError("non-owner expire")) as expire, \
                         patch.object(runner, "_account",
                                      side_effect=AssertionError("non-owner valuation")) as account, \
                         patch.object(other_ledger, "open_orders",
                                      side_effect=AssertionError("non-owner report orders")) as report_orders:
                        result = runner.run((day(2, "50", {"SPY": WATCH}),))
                        account.assert_not_called()
                        report_orders.assert_not_called()
                        inspect.assert_not_called()
                        advance.assert_not_called()
                        sync.assert_not_called()
                        expire.assert_not_called()
                    self.assertTrue(result.halted)
                    self.assertEqual(result.days[0].recon_status, "FATAL")
                    self.assertIsNone(result.final_equity)
                    self.assertIsNone(result.days[0].equity)
                    self.assertIsNone(result.days[0].cash)
                    self.assertIsNone(result.days[0].positions)
                    self.assertIsNone(result.days[0].open_orders)
                    self.assertEqual(result.days[0].actions,
                                     ("ENTRY_VETO:SPY:FATAL_RECONCILIATION",))
                    self.assertEqual(other_book.snapshot(), before)
                    self.assertEqual(other_ledger.orders(), orders)
                    self.assertEqual(self.venue.open_orders(), venue_orders)
                    self.assertEqual(self.venue.positions(), venue_positions)
                    self.assertEqual(self.venue.account_snapshot(), venue_account)
                    self.assertTrue(other_book.reconciliation_guarded())
                finally:
                    other_ledger.close()
                    other_book.close()
                if not fatal:
                    # Only the original token may finish the held check.
                    self.assertFalse(self.book.finish_reconciliation(
                        token, fatal=False))
                    self.assertFalse(self.book.reconciliation_guarded())
                else:
                    self.assertTrue(self.book.reconciliation_guarded())

    def test_mid_session_nonowner_does_not_observe_after_competing_clear(self):
        from unittest.mock import patch
        root = Path(self.tmp.name)
        other = OfflineReservations(root / "book.sqlite",
                                    session_id="2026-11-02")
        begin = self.book.begin_reconciliation
        calls = []

        def compete():
            if not calls:
                calls.append("startup")
                return begin()
            calls.append("mid-session")
            token = other.begin_reconciliation()
            self.assertIsNotNone(token)
            self.assertIsNone(begin())
            # The real competing connection finishes before the loser
            # would read venue evidence; the book is CLEAR again.
            self.assertFalse(other.finish_reconciliation(token, fatal=False))
            return None

        try:
            import alphora.runner as runner_mod
            with (patch.object(self.book, "begin_reconciliation", side_effect=compete),
                  patch("alphora.runner.reconcile", wraps=runner_mod.reconcile) as inspect,
                  patch.object(self.runner._mgr, "execute_entry") as entry,
                  patch.object(self.runner._mgr, "expire_session") as expire):
                report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
            self.assertEqual(calls, ["startup", "mid-session"])
            self.assertEqual(inspect.call_count, 2)  # startup pre/post only
            entry.assert_not_called()
            expire.assert_not_called()
            self.assertTrue(report.halted)
            self.assertIsNone(report.final_equity)
            self.assertEqual(report.days[0].recon_status, "FATAL")
            self.assertEqual(self.ledger.orders(), ())
            self.assertEqual(self.book.snapshot().cash, D("100000"))
            self.assertFalse(other.reconciliation_guarded())
        finally:
            other.close()

    def test_mid_session_nonowner_preserves_active_guard_without_inspection(self):
        from unittest.mock import patch
        token = self.book.begin_reconciliation()
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        try:
            runner = PaperSessionRunner(book=other, ledger=self.ledger,
                                        adapter=self.venue)
            with patch("alphora.runner.reconcile",
                       side_effect=AssertionError("non-owner inspection")) as inspect:
                self.assertIsNone(runner._reconcile_observed(at=mt(2)))
            inspect.assert_not_called()
            self.assertTrue(runner._fatal_recon_seen)
            self.assertTrue(other.reconciliation_guarded())
            self.assertFalse(self.book.finish_reconciliation(token, fatal=False))
        finally:
            other.close()

    def test_startup_advance_retains_guard_until_post_check(self):
        from unittest.mock import patch
        import alphora.runner as runner_mod
        root = Path(self.tmp.name)
        other = OfflineReservations(root / "book.sqlite",
                                    session_id="2026-11-02")
        other_ledger = OrderLedger(root / "orders.sqlite",
                                  session_id="2026-11-02")
        try:
            rival = PaperSessionRunner(book=other, ledger=other_ledger,
                                       adapter=self.venue)
            real_advance = self.runner._mgr.advance
            real_reconcile = runner_mod.reconcile
            checks = []
            advances = []

            def recording_reconcile(*args, **kwargs):
                checks.append(other.reconciliation_guarded())
                return real_reconcile(*args, **kwargs)

            def advance_with_contender(*args, **kwargs):
                advances.append(True)
                if len(advances) == 1:
                    # A second real runner attempts to acquire precisely at
                    # the former gap between the certificate and advance.
                    token = other.begin_reconciliation()
                    if token is not None:
                        other.finish_reconciliation(token, fatal=False)
                        self.fail("startup guard released before advance")
                    with patch.object(rival._mgr, "advance",
                                      side_effect=AssertionError("rival advance")):
                        denied = rival.run((day(2, "50", {"SPY": WATCH}),))
                    self.assertTrue(denied.halted)
                    self.assertTrue(other.reconciliation_guarded())
                    events = real_advance(*args, **kwargs)
                    self.assertTrue(other.reconciliation_guarded())
                    return events
                return real_advance(*args, **kwargs)

            with patch("alphora.runner.reconcile", side_effect=recording_reconcile), \
                 patch.object(self.runner._mgr, "advance",
                              side_effect=advance_with_contender):
                result = self.runner.run((day(2, "50", {"SPY": WATCH}),))
            self.assertGreaterEqual(len(checks), 2)
            self.assertEqual(checks[:2], [True, True])
            self.assertIn("ENTRY:SPY:ACKED", result.days[0].actions)
            self.assertEqual(result.days[0].positions,
                             (("SPY", 200, D("10000")),))
            self.assertFalse(other.reconciliation_guarded())
        finally:
            other_ledger.close()
            other.close()

    def test_startup_unverified_book_namespace_retains_guard_without_advance(self):
        from unittest.mock import patch
        self.book._db.execute(
            "CREATE TRIGGER unsupported_book_trigger AFTER UPDATE ON book_meta "
            "BEGIN SELECT 1; END")
        before = (self.ledger.orders(), self.venue.account_snapshot())
        with patch.object(self.venue, "advance",
                          wraps=self.venue.advance) as advance:
            with self.assertRaisesRegex(ValueError, "LEGACY_DISPATCH_SCHEMA_UNVERIFIED"):
                self.runner.run((day(2, "50", {"SPY": WATCH}),))
            advance.assert_not_called()
        self.assertTrue(self.runner._fatal_recon_seen)
        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        try:
            self.assertTrue(other.reconciliation_guarded())
            self.assertIsNone(other.begin_reconciliation())
            self.assertEqual(other.snapshot().cash, D("100000"))
            self.assertEqual(other.snapshot().reserved_cash, D(0))
            self.assertEqual((self.ledger.orders(),
                              self.venue.account_snapshot()), before)
        finally:
            other.close()

    def test_startup_advance_exception_retains_guard(self):
        from unittest.mock import patch
        with patch.object(self.runner._mgr, "advance",
                          side_effect=RuntimeError("injected startup failure")):
            with self.assertRaisesRegex(RuntimeError, "injected startup failure"):
                self.runner.run((day(2, "50", {"SPY": WATCH}),))
        root = Path(self.tmp.name)
        other = OfflineReservations(root / "book.sqlite",
                                    session_id="2026-11-02")
        try:
            self.assertTrue(other.reconciliation_guarded())
            self.assertIsNone(other.begin_reconciliation())
            self.assertEqual(self.ledger.orders(), ())
            self.assertEqual(self.venue.positions(), ())
        finally:
            other.close()

    def test_startup_lost_ack_warn_never_values_uncertified_account(self):
        # A real SENT intent with no venue acknowledgement remains WARN
        # throughout recovery. Do not value it before terminal containment.
        from unittest.mock import patch
        from alphora.reconcile import reconcile
        from alphora.risk import BuyProposal, PaperAccount

        key = "a" * 64
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), "2026-11-02")
        self.book.reserve_buy(key, account,
                              BuyProposal("SPY", D("10"), D("50"), D("48")),
                              reconciled=True)
        self.ledger.create(key, symbol="SPY", side="BUY", qty=10,
                           limit_price=D("50"), stop_price=D("48"), now=mt(2))
        self.ledger.mark_sent(key, now=mt(2))
        initial = reconcile(self.book, self.ledger, self.venue, at=mt(2))
        self.assertEqual(initial.status, "WARN")
        self.assertIn("LOST_ACK", {d.kind for d in initial.diffs})
        with patch.object(self.runner, "_account",
                          side_effect=ValueError("UNVERIFIED_OR_STALE_MARK")) as value, \
             patch.object(self.venue, "dispatch",
                          side_effect=AssertionError("unexpected dispatch")) as dispatch:
            result = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        value.assert_not_called()
        dispatch.assert_not_called()
        report = result.days[0]
        self.assertEqual(report.recon_status, "WARN")
        self.assertTrue(report.halted)
        self.assertIsNone(report.equity)
        self.assertIsNone(report.cash)
        self.assertIsNone(report.positions)
        self.assertIsNone(report.open_orders)
        self.assertIn("ENTRY_VETO:SPY:UNRECONCILED_ACCOUNT_MARK", report.actions)
        self.assertEqual(self.ledger.get(key).status, "SENT")
        self.assertEqual(len(self.ledger.orders()), 1)
        self.assertEqual(self.book.snapshot().reserved_cash, D("500"))
        self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_post_exit_unclean_mark_is_not_observed_or_used_for_entries(self):
        # Inject only the post-exit observation verdict; the actual runner,
        # book, manager and local venue still execute their ordinary paths.
        from dataclasses import replace
        from unittest.mock import patch
        import alphora.runner as runner_mod
        from alphora.reconcile import Diff

        for status in ("WARN", "FATAL"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                book = OfflineReservations(root / "book.sqlite",
                                           session_id="2026-11-02")
                ledger = OrderLedger(root / "orders.sqlite",
                                     session_id="2026-11-02")
                try:
                    venue = PaperBrokerAdapter()
                    runner = PaperSessionRunner(book=book, ledger=ledger,
                                                adapter=venue)
                    real_reconcile = runner_mod.reconcile
                    real_advance = runner._mgr.advance
                    advances = []
                    observations = []

                    def advance(*args, **kwargs):
                        advances.append(len(advances) + 1)
                        return real_advance(*args, **kwargs)

                    def reconcile(*args, **kwargs):
                        result = real_reconcile(*args, **kwargs)
                        if len(advances) == 2:
                            self.assertEqual(result.status, "CLEAN")
                            # A valid non-CLEAN verdict carries matching evidence.
                            kind = "CASH_DRIFT" if status == "WARN" else "CASH_MISMATCH"
                            return replace(result, status=status,
                                           diffs=(Diff(status, kind, "synthetic"),))
                        return result

                    real_account = runner._account

                    def account(*args, **kwargs):
                        if len(advances) == 2:
                            raise AssertionError(
                                "UNCERTIFIED_POST_EXIT_VALUATION")
                        return real_account(*args, **kwargs)

                    real_observe = book.observe_daily_loss

                    def observe(*args, **kwargs):
                        observations.append(len(advances))
                        return real_observe(*args, **kwargs)

                    with patch.object(runner._mgr, "advance", side_effect=advance), \
                            patch.object(runner_mod, "reconcile", side_effect=reconcile), \
                            patch.object(book, "observe_daily_loss", side_effect=observe), \
                            patch.object(runner, "_account", side_effect=account), \
                            patch.object(runner._mgr, "execute_entry",
                                         wraps=runner._mgr.execute_entry) as entry:
                        report = runner.run((day(2, "50", {"SPY": WATCH}),))
                    entry.assert_not_called()
                    self.assertNotIn(2, observations)
                    self.assertEqual(observations, [3] if status == "WARN" else [])
                    reason = ("UNRECONCILED_ACCOUNT_MARK" if status == "WARN"
                              else "FATAL_RECONCILIATION")
                    self.assertIn(f"ENTRY_VETO:SPY:{reason}", report.days[0].actions)
                    self.assertFalse(ledger.orders())
                    self.assertEqual(book.snapshot().cash, D("100000"))
                    self.assertEqual(book.snapshot().halted, status == "FATAL")
                finally:
                    ledger.close()
                    book.close()

    def test_first_entry_uses_reconciliation_after_exit_sync(self):
        # No historical pre-exit certificate may be reused after settlement.
        import alphora.runner as runner_mod
        log = []
        real_reconcile, mgr = runner_mod.reconcile, self.runner._mgr
        real_sync, real_entry = mgr.sync, mgr.execute_entry

        def recording_reconcile(*args, **kwargs):
            result = real_reconcile(*args, **kwargs)
            log.append(("recon", result))
            return result

        def recording_sync(*args, **kwargs):
            log.append(("sync", None))
            return real_sync(*args, **kwargs)

        def recording_entry(*args, recon, **kwargs):
            log.append(("entry", recon))
            return real_entry(*args, recon=recon, **kwargs)

        runner_mod.reconcile = recording_reconcile
        mgr.sync, mgr.execute_entry = recording_sync, recording_entry
        try:
            report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        finally:
            runner_mod.reconcile = real_reconcile
            mgr.sync, mgr.execute_entry = real_sync, real_entry
        self.assertIn("ENTRY:SPY:ACKED", report.days[0].actions)
        entry_at = next(i for i, (kind, _) in enumerate(log) if kind == "entry")
        before = log[:entry_at]
        last_recon = max(i for i, (kind, _) in enumerate(before) if kind == "recon")
        last_sync = max(i for i, (kind, _) in enumerate(before) if kind == "sync")
        self.assertGreater(last_recon, last_sync)
        self.assertIs(log[entry_at][1], before[last_recon][1])

    def _two_entry_session(self):
        return day(2, "50", {"SPY": WATCH, "QQQ": WATCH},
                   (("QQQ", bar(2, "40", "40", "40", "40")),))

    def test_each_buy_uses_a_distinct_fresh_reconciliation(self):
        import alphora.runner as runner_mod
        log = []
        real_reconcile, mgr = runner_mod.reconcile, self.runner._mgr
        real_entry = mgr.execute_entry

        def recording_reconcile(*args, **kwargs):
            result = real_reconcile(*args, **kwargs)
            log.append(("recon", result))
            return result

        def recording_entry(*args, recon, **kwargs):
            log.append(("entry", recon))
            return real_entry(*args, recon=recon, **kwargs)

        runner_mod.reconcile = recording_reconcile
        mgr.execute_entry = recording_entry
        try:
            report = self.runner.run((self._two_entry_session(),))
        finally:
            runner_mod.reconcile = real_reconcile
            mgr.execute_entry = real_entry
        actions = report.days[0].actions
        self.assertIn("ENTRY:QQQ:ACKED", actions)
        self.assertIn("ENTRY:SPY:ACKED", actions)
        entries = [i for i, (kind, _) in enumerate(log) if kind == "entry"]
        self.assertEqual(len(entries), 2)
        first, second = entries
        self.assertIsNot(log[first][1], log[second][1])
        self.assertTrue(any(kind == "recon" for kind, _ in log[first+1:second]))
        self.assertIs(log[second][1], log[second-1][1])

    def test_second_entry_fails_closed_on_new_venue_discrepancy(self):
        from alphora.broker.base import DispatchRequest
        mgr = self.runner._mgr
        real_entry, called = mgr.execute_entry, []

        def faulty_entry(*args, **kwargs):
            view = real_entry(*args, **kwargs)
            if not called:
                # Introduce an unknown venue order after the first BUY.
                self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                                    client_order_id="z" * 64)
            called.append(view)
            return view

        mgr.execute_entry = faulty_entry
        try:
            report = self.runner.run((self._two_entry_session(),))
        finally:
            mgr.execute_entry = real_entry
        actions = report.days[0].actions
        self.assertIn("ENTRY:QQQ:ACKED", actions)
        self.assertTrue(any(a.startswith("ENTRY_VETO:SPY:STALE_OR_UNCLEAN")
                            for a in actions), actions)
        self.assertEqual(len(called), 1)
        self.assertEqual({o.symbol for o in self.ledger.orders()}, {"QQQ"})
        # The newly observed FATAL must stay latched; broad matching and
        # expiry cannot mutate either the unknown order or the known hold.
        self.assertTrue(report.halted)
        self.assertTrue(self.book.snapshot().halted)
        unknown = self.venue.order_by_client("z" * 64)
        self.assertEqual((unknown.status, unknown.filled), ("ACCEPTED", 0))
        self.assertFalse(self.venue.fills(unknown.broker_order_id))
        known = self.ledger.orders()[0]
        self.assertEqual((known.status, known.filled), ("ACKED", 0))
        self.assertGreater(self.book.snapshot().reserved_cash, D(0))
        self.assertIsNone(report.final_equity)
        self.assertFalse(any(a.startswith(("FILL:", "EXPIRED:")) for a in actions))

    def test_mid_session_fatal_preserves_incurred_receipts_without_bulk_mutation(self):
        from alphora.broker.base import DispatchRequest
        from unittest.mock import patch
        mgr = self.runner._mgr
        actual_entry = mgr.execute_entry
        incurred = []

        def faulty_entry(*args, **kwargs):
            view = actual_entry(*args, **kwargs)
            # A known accepted local fill is incurred before FATAL is observed.
            incurred.extend(self.venue.advance({"QQQ": D("40")}, at=mt(2)))
            self.assertEqual(len(incurred), 1)
            self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                                client_order_id="z" * 64)
            return view

        with patch.object(mgr, "execute_entry", side_effect=faulty_entry), \
                patch.object(mgr, "expire_session", wraps=mgr.expire_session) as expire:
            report = self.runner.run((self._two_entry_session(),))
        expire.assert_not_called()
        self.assertTrue(report.halted)
        self.assertEqual(report.days[0].recon_status, "FATAL")
        self.assertIsNone(report.final_equity)
        unknown = self.venue.order_by_client("z" * 64)
        self.assertEqual((unknown.status, unknown.filled), ("ACCEPTED", 0))
        self.assertEqual(self.venue.fills(incurred[0].broker_order_id), tuple(incurred))
        known = self.ledger.orders()[0]
        self.assertEqual(known.broker_order_id, incurred[0].broker_order_id)
        self.assertEqual((known.status, known.filled), ("ACKED", 0))
        self.assertGreater(self.book.snapshot().reserved_cash, D(0))
        with_reopen = OfflineReservations(
            Path(self.tmp.name) / "book.sqlite", session_id="2026-11-02")
        try:
            self.assertTrue(with_reopen.snapshot().halted)
            self.assertEqual(with_reopen.snapshot().pending, self.book.snapshot().pending)
        finally:
            with_reopen.close()

    def test_terminal_reconciliation_detects_new_post_expiration_discrepancy(self):
        # Post-expiration rogue venue order must be exposed by final
        # reconciliation rather than reported as a stale CLEAN snapshot.
        from alphora.broker.base import DispatchRequest
        mgr = self.runner._mgr
        original_expire = mgr.expire_session

        def conflicting_expire(*, at):
            result = original_expire(at=at)
            self.venue.dispatch(DispatchRequest("QQQ", "BUY", 1, D("10")),
                                client_order_id="z" * 64)
            return result

        mgr.expire_session = conflicting_expire
        report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", report.days[0].actions)
        self.assertEqual(report.days[0].recon_status, "FATAL")
        self.assertTrue(report.days[0].halted)
        self.assertIsNone(report.final_equity)
        self.assertIsNone(report.days[0].equity)
        self.assertIsNone(report.days[0].cash)
        self.assertIsNone(report.days[0].positions)
        self.assertIsNone(report.days[0].open_orders)
        self.assertTrue(self.book.snapshot().halted)

    def test_terminal_warn_withholds_figures_before_valuation(self):
        from dataclasses import replace
        from unittest.mock import patch

        mgr = self.runner._mgr
        original_expire = mgr.expire_session
        original_reconcile = self.runner._reconcile_observed
        original_account = self.runner._account
        terminal = []
        reconciled = []

        def expire(*args, **kwargs):
            result = original_expire(*args, **kwargs)
            terminal.append(True)
            return result

        def reconcile(*args, **kwargs):
            result = original_reconcile(*args, **kwargs)
            if terminal:
                self.assertEqual(result.status, "CLEAN")
                reconciled.append(True)
                return replace(result, status="WARN")
            return result

        def account(*args, **kwargs):
            if terminal:
                raise ValueError("UNVERIFIED_OR_STALE_MARK")
            return original_account(*args, **kwargs)

        with (patch.object(mgr, "expire_session", side_effect=expire),
              patch.object(self.runner, "_reconcile_observed", side_effect=reconcile),
              patch.object(self.runner, "_account", side_effect=account)):
            report = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertEqual(reconciled, [True])
        d = report.days[0]
        self.assertEqual(d.recon_status, "WARN")
        self.assertTrue(d.halted)
        self.assertTrue(report.halted)
        self.assertTrue(self.book.snapshot().halted)
        self.assertIn("ENTRY:SPY:ACKED", d.actions)
        self.assertIsNone(d.equity)
        self.assertIsNone(d.cash)
        self.assertIsNone(d.positions)
        self.assertIsNone(d.open_orders)
        self.assertIsNone(report.final_equity)

    def test_terminal_loss_observation_rejects_changed_book_after_reconciliation(self):
        from unittest.mock import patch
        from alphora.risk import BuyProposal

        other = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                    session_id="2026-11-02")
        ready = []
        original_expire = self.runner._mgr.expire_session
        original_reconcile = self.runner._reconcile_observed

        def expire(*args, **kwargs):
            result = original_expire(*args, **kwargs)
            ready.append(True)
            return result

        def reconcile(*args, **kwargs):
            result = original_reconcile(*args, **kwargs)
            if ready:
                self.assertEqual(result.status, "CLEAN")
                snap = other.snapshot()
                other.reserve_buy(
                    "competing-hold", self.runner._account(snap, {"SPY": D("50")}),
                    BuyProposal("SPY", D("1"), D("50"), D("48"), D("0")),
                    reconciled=True)
            return result

        try:
            with patch.object(self.runner._mgr, "expire_session", side_effect=expire), \
                    patch.object(self.runner, "_reconcile_observed", side_effect=reconcile):
                with self.assertRaisesRegex(ValueError, "STALE_RECONCILED_BOOK_SNAPSHOT"):
                    self.runner.run((day(2, "50"),))
            self.assertEqual(other.snapshot().cash, D("100000"))
            self.assertEqual(other.snapshot().pending,
                             (("competing-hold", "SPY", 1, D("50")),))
            self.assertFalse(self.ledger.orders())
            # A changed snapshot now leaves the prearmed loss observation
            # quarantined rather than returning to CLEAR on failed evidence.
            self.assertTrue(other.snapshot().halted)
            self.assertTrue(other.reconciliation_guarded())
        finally:
            other.close()

    def test_failed_loss_publication_retains_guard_on_reopen(self):
        from unittest.mock import patch

        first = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertEqual(first.days[0].positions, (("SPY", 200, D("10000")),))
        original_orders = self.ledger.orders()
        later = PaperSessionRunner(book=self.book, ledger=self.ledger,
                                   adapter=self.venue, take_profit_pct=D("100"))
        snap = self.book.snapshot()
        # At $40 the existing 200 shares lose exactly $2,000. The actual
        # guarded observation must prearm before evaluating and publishing
        # this LOSS. Model failure of the terminal flag write itself.
        with patch.object(self.book, "_persist_halt_in_transaction",
                          side_effect=OSError("loss publication failed")) as fail:
            with self.assertRaisesRegex(OSError, "loss publication failed"):
                later._observe_guarded_daily_loss(snap, {"SPY": D("40")})
            fail.assert_called_once()
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.book.snapshot().cash, snap.cash)
        self.assertEqual(self.book.snapshot().positions, snap.positions)
        self.assertEqual(self.ledger.orders(), original_orders)

        # A fresh local runtime cannot treat the transient write failure
        # as CLEAR. Do not re-evaluate or dispatch another BUY.
        reopened = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                       session_id="2026-11-02")
        try:
            fresh = PaperSessionRunner(book=reopened, ledger=self.ledger,
                                       adapter=self.venue)
            with patch.object(self.venue, "dispatch",
                              side_effect=AssertionError("unexpected dispatch")) as dispatch:
                report = fresh.run((day(2, "40", {"SPY": WATCH}),))
                dispatch.assert_not_called()
            self.assertTrue(report.halted)
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertEqual(self.ledger.orders(), original_orders)
            self.assertEqual(reopened.snapshot().positions, snap.positions)
        finally:
            reopened.close()

    def test_guarded_loss_success_commits_halt_and_clears_only_checking(self):
        self.runner.run((day(2, "50", {"SPY": WATCH}),))
        snap = self.book.snapshot()
        # Above the inclusive threshold, the guard completes without a halt.
        clear = self.runner._observe_guarded_daily_loss(snap, {"SPY": D("40.01")})
        self.assertFalse(clear.halted)
        self.assertFalse(self.book.reconciliation_guarded())
        halted = self.runner._observe_guarded_daily_loss(clear, {"SPY": D("40")})
        self.assertTrue(halted.halted)
        self.assertFalse(self.book.reconciliation_guarded())
        self.assertEqual(self.book._meta("halted"), "1")

    def test_loss_guard_cannot_be_cleared_by_generic_reconciliation(self):
        self.runner.run((day(2, "50", {"SPY": WATCH}),))
        snap = self.book.snapshot()
        account = self.runner._account(snap, {"SPY": D("40")})
        ordinary = self.book.begin_reconciliation()
        with self.assertRaisesRegex(ValueError, "STALE_RECONCILED_BOOK_SNAPSHOT"):
            self.book.observe_daily_loss(account, reconciled=True,
                                         expected_snapshot=snap,
                                         _reconciliation_token=ordinary)
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertFalse(self.book.finish_reconciliation(ordinary, fatal=False))

        loss = self.book._begin_loss_observation()
        self.assertIsNotNone(loss)
        with self.assertRaisesRegex(ValueError, "INVALID_RECONCILIATION_RECEIPT"):
            self.book.finish_reconciliation(loss, fatal=False)
        self.assertTrue(self.book.finish_reconciliation(None, fatal=False))
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARD_CONFLICT"):
            self.book.finish_reconciliation(ordinary, fatal=False)
        wrong = "loss:" + ("0" * 32 if loss != "loss:" + "0" * 32 else "1" * 32)
        with self.assertRaisesRegex(ValueError, "STALE_RECONCILED_BOOK_SNAPSHOT"):
            self.book.observe_daily_loss(account, reconciled=True,
                                         expected_snapshot=snap,
                                         _reconciliation_token=wrong)
        self.assertTrue(self.book.reconciliation_guarded())
        self.assertEqual(self.book._meta("halted"), "0")
        self.assertEqual(self.book.snapshot().positions, snap.positions)
        result = self.book.observe_daily_loss(account, reconciled=True,
                                              expected_snapshot=snap,
                                              _reconciliation_token=loss)
        self.assertTrue(result.halted)
        self.assertFalse(self.book.reconciliation_guarded())
        self.assertEqual(self.book._meta("halted"), "1")
        with self.assertRaisesRegex(ValueError, "STALE_RECONCILED_BOOK_SNAPSHOT"):
            self.book.observe_daily_loss(account, reconciled=True,
                                         expected_snapshot=snap,
                                         _reconciliation_token=loss)

    def test_process_death_after_loss_prearm_preserves_quarantine(self):
        import subprocess
        import sys
        from unittest.mock import patch

        self.runner.run((day(2, "50", {"SPY": WATCH}),))
        snap = self.book.snapshot()
        original_orders = self.ledger.orders()
        # Kill a real child after durable prearm, at the account-evaluation
        # boundary. The helper runs the actual local runner path, not a
        # stand-alone SQLite model. No venue dispatch is made in the child.
        script = """
import os
import sys
from pathlib import Path
from decimal import Decimal as D
from alphora.reservations import OfflineReservations
from alphora.orders import OrderLedger
from alphora.broker.paper import PaperBrokerAdapter
from alphora.runner import PaperSessionRunner
root = Path(sys.argv[1])
book = OfflineReservations(root / "book.sqlite", session_id="2026-11-02",
                           storage_mode="reopen")
ledger = OrderLedger(root / "orders.sqlite", session_id="2026-11-02")
runner = PaperSessionRunner(book=book, ledger=ledger, adapter=PaperBrokerAdapter())
def die(*args):
    os._exit(73)
runner._account = die
runner._observe_guarded_daily_loss(book.snapshot(), {"SPY": D("40")})
raise AssertionError("did not reach crash boundary")
"""
        child = subprocess.run([sys.executable, "-c", script, self.tmp.name],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 73, child.stderr)
        reopened = OfflineReservations(Path(self.tmp.name) / "book.sqlite",
                                       session_id="2026-11-02", storage_mode="reopen")
        try:
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertEqual(reopened._meta("halted"), "0")
            self.assertEqual(reopened.snapshot().cash, snap.cash)
            self.assertEqual(reopened.snapshot().positions, snap.positions)
            fresh = PaperSessionRunner(book=reopened, ledger=self.ledger,
                                       adapter=self.venue)
            with patch.object(self.venue, "dispatch",
                              side_effect=AssertionError("unexpected dispatch")) as dispatch:
                report = fresh.run((day(2, "40", {"SPY": WATCH}),))
                dispatch.assert_not_called()
            self.assertTrue(report.halted)
            self.assertTrue(reopened.reconciliation_guarded())
            self.assertEqual(self.ledger.orders(), original_orders)
        finally:
            reopened.close()

    def test_clean_terminal_reconciliation_allows_precise_fee_loss_observation(self):
        # The paper report must value settled positions and the order fee,
        # then independently attest its terminal portfolio state.
        self.venue = PaperBrokerAdapter(fee_per_order=D("1"))
        self.runner = PaperSessionRunner(
            book=self.book, ledger=self.ledger, adapter=self.venue,
            take_profit_pct=D("50"), fee_budget=D("1"))
        report = self.runner.run((day(2, "30", {"SPY": WATCH}),))
        self.assertEqual(report.days[0].recon_status, "CLEAN")
        self.assertEqual(report.final_equity, D("99999"))
        self.assertFalse(report.halted)

    def test_missing_held_symbol_mark_is_never_treated_as_break_even(self):
        self.runner.run((day(2, "50", {"SPY": WATCH}),))
        previous = self.book.snapshot()
        missing = SessionDay(
            "2026-11-02", mt(2),
            {"QQQ": bar(2, "25", "25", "25", "25")}, {})
        # A fresh in-memory runner must not silently value an existing
        # position at its cost basis when its actual mark is unavailable.
        fresh = PaperSessionRunner(book=self.book, ledger=self.ledger,
                                   adapter=self.venue)
        with self.assertRaisesRegex(ValueError, "UNVERIFIED_OR_STALE_MARK"):
            fresh.run((missing,))
        self.assertEqual(self.book.snapshot(), previous)
        with self.assertRaisesRegex(ValueError, "SESSION_ROLLOVER_UNSUPPORTED"):
            fresh.run((day(3, "40"),))
        self.assertEqual(self.book.snapshot(), previous)

    def test_timestamp_must_match_us_eastern_session_and_unbounded_input_fails_closed(self):
        original = self.book.snapshot()
        original_orders = self.ledger.orders()
        # Nov 3 21:00 UTC is Nov 3 16:00 ET, not session Nov 2.
        # A past/future timestamp cannot masquerade as an executable
        # same-session mark just because the bar and book IDs agree.
        mismatched = SessionDay(
            "2026-11-02", mt(3), {"SPY": bar(2, "50", "50", "50", "50")},
            {"SPY": WATCH})
        with self.assertRaisesRegex(ValueError, "INVALID_SESSION_DAY"):
            self.runner.run((mismatched,))
        # An endless batch must stop after at most two elements; never
        # materialize the full iterator or process any hypothetical order.
        with self.assertRaisesRegex(ValueError, "SESSION_ROLLOVER_UNSUPPORTED"):
            self.runner.run(repeat(day(2, "50", {"SPY": WATCH})))
        self.assertEqual(self.book.snapshot(), original)
        self.assertEqual(self.ledger.orders(), original_orders)
        self.assertEqual(self.venue.positions(), ())
        # UTC calendar rollover is not automatically an ET day rollover.
        valid_late_utc = SessionDay(
            "2026-11-02", datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc),
            {"SPY": bar(2, "50", "50", "50", "50")}, {})
        self.assertEqual(self.runner.run((valid_late_utc,)).days[0].day,
                         "2026-11-02")

    def test_empty_session_batch_fails_closed_without_invented_equity(self):
        self.runner.run((day(2, "50", {"SPY": WATCH}),))
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        with self.assertRaisesRegex(ValueError, "MISSING_SESSION_MARK"):
            self.runner.run(())
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_orders)
        self.assertEqual(self.venue.positions(), before_venue)

    def test_paper_account_mark_is_independent_of_caller_decimal_precision(self):
        # Regression: 200 * $40.01 + $90k cash is $98,002, NOT $98,000.
        # A caller precision of 3 previously rounded this above-threshold
        # mark down to the exact 2% daily-loss halt boundary.
        snap = PaperBookSnapshot(
            cash=D("90000"), reserved_cash=D(0),
            available_cash=D("90000"),
            positions=(("SPY", 200, D("10000")),),
            pending=(), halted=False, session_id="2026-11-02")
        for precision in (3, 6, 28, 80):
            with self.subTest(precision=precision), localcontext() as ctx:
                ctx.prec = precision
                account = self.runner._account(snap, {"SPY": D("40.01")})
                self.assertEqual(account.equity, D("98002"))
                self.assertEqual(account.day_pnl, D("-1998"))
                self.assertGreater(account.equity, D("98000"))
        # Extreme finite values that cannot be summed exactly inside the
        # bounded accounting context must fail closed, never misstate P&L.
        with self.assertRaisesRegex(ValueError, "INEXACT_PAPER_ACCOUNT"):
            self.runner._account(snap, {"SPY": D("1e60")})

    def test_report_and_loss_observation_use_post_fill_fee_equity(self):
        # The first pre-entry mark is $100,000. A same-day synthetic buy
        # costing a $1 fee makes the *settled* equity $99,999; the final
        # report must not silently return the stale pre-fill $100,000.
        venue = PaperBrokerAdapter(fee_per_order=D("1"))
        runner = PaperSessionRunner(
            book=self.book, ledger=self.ledger, adapter=venue,
            fee_budget=D("1"), take_profit_pct=D("50"))
        report = runner.run((day(2, "60", {"SPY": WATCH}),))
        final = self.book.snapshot()
        self.assertTrue(any(a.startswith("ENTRY:SPY:")
                            for a in report.days[0].actions))
        self.assertEqual(final.positions[0][0], "SPY")
        expected_equity = final.cash + final.positions[0][1] * D("60")
        self.assertEqual(expected_equity, D("99999"))
        self.assertEqual(report.days[0].equity, expected_equity)
        self.assertEqual(report.final_equity, expected_equity)
        self.assertFalse(report.days[0].halted)

    def test_inexact_paper_mark_rejected_before_account_or_venue_mutation(self):
        # The offline paper venue rounds each supplied mark to cents while
        # runner equity was formerly computed at the raw mark. Refuse a
        # fractional-cent mark rather than diverging on held valuation,
        # loss-limit enforcement and reported final equity.
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        for price, reason in (
            ("50.004", "INEXACT_PAPER_MARK"),
            ("50.005", "INEXACT_PAPER_MARK"),
            ("NaN", "INVALID_MARKS"),
            ("Infinity", "INVALID_MARKS"),
        ):
            with self.subTest(price=price):
                with self.assertRaisesRegex(ValueError, reason):
                    self.runner.run((day(2, price, {"SPY": WATCH}),))
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_orders)
                self.assertEqual(self.venue.positions(), before_venue)
        # A rejected first mark must not poison a later valid same-day call.
        accepted = self.runner.run((day(2, "50.00", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", accepted.days[0].actions)
        self.assertEqual(accepted.final_equity, D("100000"))

    def test_malformed_session_signals_rejected_before_any_paper_mutation(self):
        # Previously None caused AttributeError after advance/sync and a
        # zero explicit stop silently fell back to the implicit 4% stop.
        # Neither should consume the session or create a paper order.
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        invalid_signals = (
            None,
            {"SPY": None},
            {None: WATCH},
            {"SPY": SessionSignal("WATCHLIST", "VERIFIED", D("0"))},
            {"SPY": SessionSignal("WATCHLIST", "VERIFIED", D("NaN"))},
            {"SPY": SessionSignal("WATCHLIST", "VERIFIED", D("50"))},
            {"SPY": SessionSignal("WATCHLIST", "VERIFIED", D("51"))},
            {"SPY": SessionSignal("WATCHLIST", "VERIFIED", "45")},
        )
        for bad in invalid_signals:
            with self.subTest(signals=repr(bad)):
                supplied = SessionDay("2026-11-02", mt(2),
                                      {"SPY": bar(2, "50", "50", "50", "50")},
                                      bad)
                with self.assertRaisesRegex(ValueError, "INVALID_SESSION_SIGNAL"):
                    self.runner.run((supplied,))
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_orders)
                self.assertEqual(self.venue.positions(), before_venue)
                self.assertIsNone(self.runner._last_day)
        # Valid input may still be run after any rejected malformed signals.
        accepted = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", accepted.days[0].actions)

    def test_invalid_symbol_and_signal_fields_preflight_before_paper_mutation(self):
        # A well-formed SPY order must not slip through because another
        # caller-provided signal is malformed. The whole input is rejected
        # before advancing paper marks or consuming this session.
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_positions = self.venue.positions()
        before_working = self.venue.open_orders()
        invalid = (
            {"SPY": WATCH, "ZZ invalid": WATCH},
            {"SPY": WATCH, "ZZZZZZZZZZZ": WATCH},
            {"SPY": WATCH, "": WATCH},
            {"SPY": SessionSignal(None, "VERIFIED")},
            {"SPY": SessionSignal("WATCHLIST", None)},
            {"SPY": SessionSignal(["WATCHLIST"], "VERIFIED")},
            {"SPY": SessionSignal("WATCHLIST", ["VERIFIED"])},
        )
        for signals in invalid:
            with self.subTest(signals=repr(signals)):
                supplied = SessionDay("2026-11-02", mt(2),
                                      {"SPY": bar(2, "50", "50", "50", "50")},
                                      signals)
                with self.assertRaisesRegex(ValueError, "INVALID_SESSION_SIGNAL"):
                    self.runner.run((supplied,))
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_orders)
                self.assertEqual(self.venue.positions(), before_positions)
                self.assertEqual(self.venue.open_orders(), before_working)
                self.assertIsNone(self.runner._last_day)

        # The venue rejects an invalid mark symbol itself, but only after
        # the runner formerly marked the session as consumed. Fail earlier.
        bad_bars = {"SPY": bar(2, "50", "50", "50", "50"),
                    "ZZ invalid": bar(2, "50", "50", "50", "50")}
        with self.assertRaisesRegex(ValueError, "INVALID_MARKS"):
            self.runner.run((SessionDay("2026-11-02", mt(2),
                                        bad_bars, {"SPY": WATCH}),))
        self.assertEqual(self.book.snapshot(), before_book)
        self.assertEqual(self.ledger.orders(), before_orders)
        self.assertEqual(self.venue.positions(), before_positions)
        self.assertIsNone(self.runner._last_day)
        accepted = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", accepted.days[0].actions)

    def test_missing_session_marks_fail_closed_before_mutation(self):
        # An empty day with no prices previously returned the original
        # $100,000 as though a current session mark had been supplied.
        # Malformed bars containers likewise must fail with a stable error
        # before the venue, book or ledger can advance.
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        before_working = self.venue.open_orders()
        for bars, error in (({}, "MISSING_SESSION_MARK"),
                            (None, "INVALID_MARKS"),
                            ([], "INVALID_MARKS")):
            with self.subTest(bars=repr(bars)):
                supplied = SessionDay("2026-11-02", mt(2), bars, {})
                with self.assertRaisesRegex(ValueError, error):
                    self.runner.run((supplied,))
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_orders)
                self.assertEqual(self.venue.positions(), before_venue)
                self.assertEqual(self.venue.open_orders(), before_working)
                self.assertIsNone(self.runner._last_day)
        accepted = self.runner.run((day(2, "50", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", accepted.days[0].actions)

    def test_cent_executable_default_stop_limits_low_price_risk(self):
        # Mark $0.02, default 4% stop would be a non-executable $0.0192.
        # Nearest *lower* executable tick is $0.01. Risk must be sized
        # against a real $0.01 per-share loss, not a fictitious $0.0008.
        report = self.runner.run((day(2, "0.02", {"SPY": WATCH}),))
        buys = [o for o in self.ledger.orders() if o.side == "BUY"]
        self.assertEqual(len(buys), 1)
        order, = buys
        self.assertEqual(order.stop_price, D("0.01"))
        self.assertEqual(order.qty, 50000)
        self.assertEqual((D("0.02") - order.stop_price) * order.qty,
                         D("500"))  # approved 0.5% of $100,000
        self.assertEqual(self.book.snapshot().positions,
                         (("SPY", 50000, D("1000")),))
        self.assertEqual(report.final_equity, D("100000"))

    def test_fractional_cent_or_unrepresentable_stop_rejects_before_mutation(self):
        # $0.01 cannot support a positive stop below the entry price when
        # both marks and fills use cents. Caller-supplied subcent stops
        # cannot quietly become a much larger real tick-loss exposure.
        before_book = self.book.snapshot()
        before_orders = self.ledger.orders()
        before_venue = self.venue.positions()
        cases = (
            ("0.01", WATCH, "UNREPRESENTABLE_PAPER_STOP"),
            ("0.02", SessionSignal("WATCHLIST", "VERIFIED", D("0.019")),
             "INEXACT_PAPER_STOP"),
            ("50.00", SessionSignal("WATCHLIST", "VERIFIED", D("49.999")),
             "INEXACT_PAPER_STOP"),
        )
        for price, signal, reason in cases:
            with self.subTest(price=price, reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    self.runner.run((day(2, price, {"SPY": signal}),))
                self.assertEqual(self.book.snapshot(), before_book)
                self.assertEqual(self.ledger.orders(), before_orders)
                self.assertEqual(self.venue.positions(), before_venue)
                self.assertEqual(self.venue.open_orders(), ())
                self.assertIsNone(self.runner._last_day)
        accepted = self.runner.run((day(2, "0.02", {"SPY": WATCH}),))
        self.assertIn("ENTRY:SPY:ACKED", accepted.days[0].actions)

    def test_default_stop_floors_to_cent_for_nonpenny_mark(self):
        report = self.runner.run((day(2, "40.01", {"SPY": WATCH}),))
        buys = [o for o in self.ledger.orders() if o.side == "BUY"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0].stop_price, D("38.40"))
        self.assertEqual(buys[0].qty, 249)  # $10,000 instrument cap
        self.assertLessEqual(
            buys[0].qty * (D("40.01") - buys[0].stop_price), D("500"))
        self.assertEqual(report.final_equity, D("100000"))

    def test_day_and_config_validation(self):
        for kw in ({"mark_price": "mid"}, {"take_profit_pct": D("-1")},
                   {"stop_fraction": D("nan")}, {"fee_budget": D("-1")}):
            with self.subTest(kw=kw):
                with self.assertRaisesRegex(ValueError, "INVALID"):
                    PaperSessionRunner(book=self.book, ledger=self.ledger,
                                       adapter=self.venue, **kw)
        naive = SessionDay("2026-11-02", datetime(2026, 11, 2), {}, {})
        with self.assertRaisesRegex(ValueError, "INVALID_SESSION_DAY"):
            self.runner.run((naive,))
        again = SessionDay("2026-11-02", mt(2),
                           {"SPY": bar(2, "1", "1", "1", "1")}, {})
        self.runner.run((again,))
        with self.assertRaisesRegex(ValueError, "INVALID_SESSION_DAY"):
            self.runner.run((again,))  # non-increasing day rejected


if __name__ == "__main__":
    unittest.main()
