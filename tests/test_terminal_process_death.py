"""Process-death diagnostic for accepted, unsettled paper receipts.

Only an in-memory paper venue and asserted synthetic partial receipts are
used. The child dies before the exception handler can publish FATAL.
A fresh empty venue cannot authorize settlement; containment is not recovery.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import DEFAULT, patch

from alphora.broker.base import BrokerOrderView, FillEvent
from alphora.broker.manager import PaperOrderManager
from alphora.broker.paper import PaperBrokerAdapter
from alphora.decision import EntryPlan
from alphora.orders import OrderLedger
from alphora.reconcile import Reconciliation, reconcile
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount

SESSION = "2026-11-02"
KEY = "a" * 64
FRESH_KEY = "b" * 64
T0 = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)


def at(seconds=0):
    return T0 + timedelta(seconds=seconds)


def plan(key):
    return EntryPlan(True, "PAPER_BUY_ALLOWED",
                     BuyProposal("SPY", D("100"), D("50"), D("48")), key)


def account(cash):
    return PaperAccount(D("100000"), D("100000"), cash, D("0"), SESSION)


def crash_during_book_write(root, status, *, should_crash=True,
                            cut=None, journal=None):
    book = OfflineReservations(root / "book.sqlite", session_id=SESSION)
    ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
    if journal is not None:
        assert book._db.execute("PRAGMA journal_mode=" + journal).fetchone() == (
            journal.lower(),)
    venue = PaperBrokerAdapter()
    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
    manager.execute_entry(plan(KEY), account(D("100000")), fee_budget=D("10"),
                          recon=reconcile(book, ledger, venue, at=at()),
                          now=at(), reconciled=True)
    order = venue.order_by_client(KEY)
    prior = FillEvent("test-partial", order.broker_order_id, KEY, "SPY", "BUY",
                      40, D("49"), D("2"), at(1))
    ledger.record_fill(KEY, prior.fill_id, prior.qty, prior.price,
                       fee=prior.fee, occurred_at=prior.occurred_at, now=at(1))
    book.record_hypothetical_fill(KEY, prior.fill_id, prior.qty, prior.price,
                                  fee=prior.fee)
    fresh = FillEvent("mixed-terminal-interrupted", order.broker_order_id,
                      KEY, "SPY", "BUY", 20, D("49"), D("1"), at(2))
    terminal = replace(order, status=status, filled=60, avg_fill_price=D("49"))
    original = book._record_buy_fill_locked

    def die_after_write(intent_id, fill_id, *args, **kwargs):
        result = original(intent_id, fill_id, *args, **kwargs)
        if should_crash and fill_id == fresh.fill_id:
            # Accepted receipt must already be durable; no Python cleanup,
            # rollback handler or FATAL publication is allowed to run.
            assert ledger.get(KEY).filled == 60
            os._exit(73)
        return result

    preflight = book._preflight_partial_terminal_release
    release = manager._release_venue_cancel_or_expiry
    record_fill = ledger.record_fill
    mixed_fill = book.record_mixed_terminal_buy_fills

    def ledger_commit_cut(*args, **kwargs):
        result = record_fill(*args, **kwargs)
        if cut == "after_fresh_ledger":
            assert ledger.get(KEY).filled == 60
            assert book.snapshot().cash == D("98038")
            os._exit(75)
        return result

    def book_commit_cut(*args, **kwargs):
        result = mixed_fill(*args, **kwargs)
        if cut == "after_fresh_book":
            assert ledger.get(KEY).filled == 60
            assert book.snapshot().cash == D("97057")
            os._exit(75)
        return result

    def preflight_cut(*args, **kwargs):
        result = preflight(*args, **kwargs)
        if cut == "after_preflight":
            assert ledger.get(KEY).status == "PARTIALLY_FILLED"
            os._exit(74)
        return result

    def release_cut(view):
        if cut == "after_terminal":
            assert ledger.get(KEY).status == status
            os._exit(74)
        return release(view)

    with patch.object(venue, "order_status", return_value=terminal), \
            patch.object(venue, "order_by_client", return_value=terminal), \
            patch.object(venue, "fills", return_value=(prior, fresh)), \
            patch.object(venue, "dispatch", side_effect=AssertionError("redispatch")), \
            patch.object(book, "_record_buy_fill_locked", side_effect=die_after_write), \
            patch.object(ledger, "record_fill", side_effect=ledger_commit_cut), \
            patch.object(book, "record_mixed_terminal_buy_fills", side_effect=book_commit_cut), \
            patch.object(book, "_preflight_partial_terminal_release", side_effect=preflight_cut), \
            patch.object(manager, "_release_venue_cancel_or_expiry", side_effect=release_cut):
        manager.sync(now=at(3))
    if should_crash or cut is not None:
        raise AssertionError("crash point not reached")
    book.close()
    ledger.close()


class TerminalProcessDeathTests(unittest.TestCase):
    def test_cold_empty_venue_retains_accepted_obligations_and_vetoes_admission(self):
        for status in ("CANCELLED", "EXPIRED"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                child = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--crash", tmp, status],
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    before = book.snapshot()
                    self.assertEqual(before.cash, D("98038"))
                    self.assertEqual(before.reserved_cash, D("3008"))
                    self.assertEqual(before.positions, (("SPY", 40, D("1962")),))
                    accepted = ledger.fills(KEY)
                    self.assertEqual(ledger.get(KEY).filled, 60)
                    self.assertEqual({f.fill_id: (f.qty, f.price, f.fee) for f in accepted},
                                     {"test-partial": (40, D("49"), D("2")),
                                      "mixed-terminal-interrupted": (20, D("49"), D("1"))})
                    self.assertTrue(before.halted)
                    self.assertEqual(book._guard_state()[0], "CHECKING")
                    original_orders = ledger.orders()
                    original_rows = ledger._transaction_rows()
                    venue = PaperBrokerAdapter()
                    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                    # The interrupted owner is not ours. No observation or
                    # certificate may escape the guarded reconcile path.
                    with patch.multiple(
                            venue, account_snapshot=DEFAULT, positions=DEFAULT,
                            open_orders=DEFAULT, order_status=DEFAULT,
                            order_by_client=DEFAULT, fills=DEFAULT) as reads:
                        for moment in (at(4), at(5)):
                            with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                                reconcile(book, ledger, venue, at=moment)
                            self.assertEqual(book._guard_state()[0], "CHECKING")
                            self.assertEqual(book.snapshot(), before)
                        for read in reads.values():
                            read.assert_not_called()
                    # Direct legacy sync still inspects the empty venue;
                    # missing accepted obligations must promote to FATAL.
                    with patch.object(venue, "dispatch",
                                      side_effect=AssertionError("unexpected dispatch")) as dispatch, \
                            patch.object(venue, "cancel",
                                         side_effect=AssertionError("unexpected cancel")) as cancel:
                        for moment in (at(6), at(7)):
                            with self.assertRaisesRegex(RuntimeError, "^VENUE_ORDER_MISSING$"):
                                manager.sync(now=moment)
                            self.assertEqual(book._guard_state()[0], "FATAL")
                            self.assertEqual(book.snapshot(), before)
                            self.assertEqual(ledger.orders(), original_orders)
                            self.assertEqual(ledger.fills(KEY), accepted)
                            self.assertEqual(ledger._transaction_rows(), original_rows)
                        dispatch.assert_not_called()
                        cancel.assert_not_called()
                    self._assert_fatal_admission_refused(book, ledger, before, at(8))
                    self.assertEqual(ledger.orders(), original_orders)
                    self.assertEqual(ledger._transaction_rows(), original_rows)
                finally:
                    book.close()
                    ledger.close()
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                    self.assertEqual(book._guard_state()[0], "FATAL")
                    self.assertEqual(ledger.fills(KEY), accepted)
                    self.assertIsNone(ledger.get(FRESH_KEY))
                    self._assert_fatal_admission_refused(book, ledger, before, at(9))
                    self.assertEqual(ledger.orders(), original_orders)
                    self.assertEqual(ledger._transaction_rows(), original_rows)
                finally:
                    book.close()
                    ledger.close()


    def test_fresh_receipt_commit_cuts_veto_cold_admission_before_inspection(self):
        """Diagnostic #42: early fresh-receipt cuts must deny new obligations.

        No recovery or venue read is allowed to manufacture the veto after
        reopening. The existing accepted ledger receipts must survive even
        when the book has not committed the fresh receipt. This test exercises
        legacy admission entry points, not independent authority enrollment.
        """
        for journal in ("DELETE", "WAL"):
            for status in ("CANCELLED", "EXPIRED"):
                for cut in ("after_fresh_ledger", "after_fresh_book"):
                    with (self.subTest(journal=journal, status=status, cut=cut),
                          tempfile.TemporaryDirectory() as tmp):
                        root = Path(tmp)
                        child = subprocess.run(
                            [sys.executable, str(Path(__file__).resolve()),
                             "--terminal-cut", tmp, status, cut, journal],
                            capture_output=True, text=True, timeout=60, check=False)
                        self.assertEqual(child.returncode, 75, child.stdout + child.stderr)
                        book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                                   storage_mode="reopen")
                        ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                        try:
                            before = book.snapshot()
                            self.assertEqual(ledger.get(KEY).status, "PARTIALLY_FILLED")
                            self.assertEqual(ledger.get(KEY).filled, 60)
                            accepted = ledger.fills(KEY)
                            self.assertEqual({f.fill_id: (f.qty, f.price, f.fee)
                                              for f in accepted}, {
                                "test-partial": (40, D("49"), D("2")),
                                "mixed-terminal-interrupted": (20, D("49"), D("1")),
                            })
                            if cut == "after_fresh_ledger":
                                self.assertEqual(before.cash, D("98038"))
                                self.assertEqual(before.reserved_cash, D("3008"))
                                self.assertEqual(before.positions, (("SPY", 40, D("1962")),))
                            else:
                                self.assertEqual(before.cash, D("97057"))
                                self.assertEqual(before.reserved_cash, D("2007"))
                                self.assertEqual(before.positions, (("SPY", 60, D("2943")),))
                            rows = ledger._transaction_rows()
                            # Probe SELL first: the fence itself must reject,
                            # without creating an order or calling a venue.
                            with self.subTest(admission="SELL"):
                                with self.assertRaises(ValueError):
                                    with book.local_new_sell_intent_fence():
                                        pass
                            with self.subTest(admission="BUY"):
                                with self.assertRaises(ValueError):
                                    book.reserve_buy(
                                        FRESH_KEY, account(before.cash),
                                        BuyProposal("QQQ", D("10"), D("50"), D("48")),
                                        reconciled=True)
                            # Discriminate the guard from the unrelated
                            # marked-position BUY veto; retain both original
                            # admission probes above.
                            self.assertTrue(before.halted)
                            self.assertEqual(book._guard_state()[0], "CHECKING")
                            with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                                with book.local_new_sell_intent_fence():
                                    pass
                            with self.assertRaisesRegex(ValueError, "^PAPER_BOOK_HALTED$"):
                                book.reserve_buy(
                                    FRESH_KEY, account(before.cash),
                                    BuyProposal("QQQ", D("10"), D("50"), D("48")),
                                    reconciled=True)
                            self.assertIsNone(ledger.get(FRESH_KEY))
                            self.assertEqual(ledger.fills(KEY), accepted)
                            self.assertEqual(ledger._transaction_rows(), rows)
                            self.assertEqual(book.snapshot(), before)
                        finally:
                            book.close()
                            ledger.close()

    def test_terminal_preflight_and_publication_death_retain_local_veto(self):
        """Both cuts preserve settled receipts and reject new obligations.

        This exercises local single-session containment only. It does not
        prove independently authenticated recovery or rollback protection.
        """
        for journal in ("DELETE", "WAL"):
            for status in ("CANCELLED", "EXPIRED"):
                for cut in ("after_preflight", "after_terminal"):
                    with self.subTest(journal=journal, status=status, cut=cut), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        child = subprocess.run(
                            [sys.executable, str(Path(__file__).resolve()),
                             "--terminal-cut", tmp, status, cut, journal],
                            capture_output=True, text=True, timeout=60, check=False)
                        self.assertEqual(child.returncode, 74, child.stdout + child.stderr)
                        book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                                   storage_mode="reopen")
                        ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                        try:
                            before = book.snapshot()
                            self.assertEqual(before.cash, D("97057"))
                            self.assertEqual(before.reserved_cash, D("2007"))
                            self.assertEqual(before.positions, (("SPY", 60, D("2943")),))
                            self.assertTrue(before.halted)
                            self.assertEqual(book._guard_state()[0], "CHECKING")
                            self.assertEqual(ledger.get(KEY).status,
                                             "PARTIALLY_FILLED" if cut == "after_preflight"
                                             else status)
                            self.assertEqual(ledger.get(KEY).filled, 60)
                            accepted = ledger.fills(KEY)
                            self.assertEqual({f.fill_id: (f.qty, f.price, f.fee)
                                              for f in accepted}, {
                                "test-partial": (40, D("49"), D("2")),
                                "mixed-terminal-interrupted": (20, D("49"), D("1")),
                            })
                            rows = ledger._transaction_rows()
                            fresh = BuyProposal("QQQ", D("10"), D("50"), D("48"))
                            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                                book.reserve_buy(FRESH_KEY, account(before.cash), fresh,
                                                 reconciled=True)
                            with self.assertRaisesRegex(ValueError, "RECONCILIATION_GUARDED"):
                                with book.local_new_sell_intent_fence():
                                    self.fail("new SELL admitted")
                            venue = PaperBrokerAdapter()
                            manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                            clean = Reconciliation("CLEAN", SESSION, at(4), (),
                                                   before.cash, before.cash, 0)
                            with patch.object(venue, "dispatch") as dispatch, \
                                    patch.object(venue, "cancel") as cancel:
                                with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                                    manager.execute_entry(
                                        EntryPlan(True, "PAPER_BUY_ALLOWED", fresh, FRESH_KEY),
                                        account(before.cash), recon=clean, now=at(4),
                                        reconciled=True)
                                dispatch.assert_not_called()
                                cancel.assert_not_called()
                            self.assertIsNone(ledger.get(FRESH_KEY))
                            self.assertEqual(ledger._transaction_rows(), rows)
                            self.assertEqual(ledger.fills(KEY), accepted)
                            self.assertEqual(book.snapshot(), before)
                        finally:
                            book.close()
                            ledger.close()


    def test_terminal_guard_requires_owned_or_explicitly_bound_token(self):
        """Foreign CHECKING is not authority for terminal publication."""
        for journal in ("DELETE", "WAL"):
            for status in ("CANCELLED", "EXPIRED"):
                for mode in ("foreign", "foreign_clears", "bound"):
                    with (self.subTest(journal=journal, status=status, mode=mode),
                          tempfile.TemporaryDirectory() as tmp):
                        root = Path(tmp)
                        book = OfflineReservations(root / "book.sqlite", session_id=SESSION)
                        ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                        owner = None
                        try:
                            self.assertEqual(book._db.execute(
                                "PRAGMA journal_mode=" + journal).fetchone(),
                                (journal.lower(),))
                            venue = PaperBrokerAdapter()
                            manager = PaperOrderManager(book=book, ledger=ledger,
                                                        adapter=venue)
                            manager.execute_entry(
                                plan(KEY), account(D("100000")), fee_budget=D("10"),
                                recon=reconcile(book, ledger, venue, at=at()),
                                now=at(), reconciled=True)
                            order = venue.order_by_client(KEY)
                            receipts = (
                                FillEvent("guard-prior", order.broker_order_id, KEY,
                                          "SPY", "BUY", 40, D("49"), D("2"), at(1)),
                                FillEvent("guard-fresh", order.broker_order_id, KEY,
                                          "SPY", "BUY", 20, D("49"), D("1"), at(2)),
                            )
                            for fill in receipts:
                                ledger.record_fill(KEY, fill.fill_id, fill.qty,
                                                   fill.price, fee=fill.fee,
                                                   occurred_at=fill.occurred_at, now=at(2))
                                book.record_hypothetical_fill(
                                    KEY, fill.fill_id, fill.qty, fill.price, fee=fill.fee)
                            terminal = replace(order, status=status, filled=60,
                                               avg_fill_price=D("49"))
                            owner = OfflineReservations(root / "book.sqlite",
                                                        session_id=SESSION,
                                                        storage_mode="reopen")
                            token = owner.begin_reconciliation()
                            self.assertIsNotNone(token)
                            before = book.snapshot()
                            accepted = ledger.fills(KEY)
                            rows = ledger._transaction_rows()
                            real_begin = book.begin_reconciliation

                            def contested_begin():
                                observed = real_begin()
                                self.assertIsNone(observed)
                                if mode == "foreign_clears":
                                    # A clears after B observes None, but before
                                    # B's terminal publication or release.
                                    self.assertFalse(owner.finish_reconciliation(
                                        token, fatal=False))
                                return observed

                            with (patch.object(book, "begin_reconciliation",
                                               side_effect=contested_begin) as begin,
                                  patch.object(venue, "order_status",
                                               return_value=terminal),
                                  patch.object(venue, "order_by_client",
                                               return_value=terminal),
                                  patch.object(venue, "fills", return_value=receipts),
                                  patch.object(venue, "dispatch",
                                               side_effect=AssertionError("dispatch")) as dispatch,
                                  patch.object(venue, "cancel",
                                               side_effect=AssertionError("cancel")) as cancel,
                                  patch.object(book, "_preflight_partial_terminal_release",
                                               wraps=book._preflight_partial_terminal_release) as preflight):
                                if mode == "bound":
                                    manager.sync(now=at(3), _reconciliation_token=token)
                                    begin.assert_not_called()
                                    preflight.assert_called_once()
                                    self.assertEqual(book._guard_state(),
                                                     ("CHECKING", token))
                                    self.assertEqual(ledger.get(KEY).status, status)
                                    self.assertEqual(book.snapshot().reserved_cash, D("0"))
                                    self.assertFalse(owner.finish_reconciliation(
                                        token, fatal=False))
                                    self.assertFalse(book.snapshot().halted)
                                else:
                                    with self.assertRaisesRegex(
                                            ValueError,
                                            "^TERMINAL_RECONCILIATION_OWNER_REQUIRED$"):
                                        manager.sync(now=at(3))
                                    begin.assert_called_once()
                                    preflight.assert_not_called()
                                    self.assertEqual(book._guard_state(), ("FATAL", None))
                                    self.assertEqual(book.snapshot(), before)
                                    self.assertEqual(ledger.get(KEY).status,
                                                     "PARTIALLY_FILLED")
                                    self.assertEqual(ledger._transaction_rows(), rows)
                                    self.assertEqual(book.snapshot().reserved_cash, D("2007"))
                                    with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                                        book.reserve_buy(
                                            FRESH_KEY, account(before.cash),
                                            BuyProposal("QQQ", D("10"), D("50"), D("48")),
                                            reconciled=True)
                                    with self.assertRaisesRegex(
                                            ValueError, "RECONCILIATION_GUARDED"):
                                        with book.local_new_sell_intent_fence():
                                            self.fail("new SELL admitted")
                                dispatch.assert_not_called()
                                cancel.assert_not_called()
                            self.assertEqual(ledger.fills(KEY), accepted)
                            self.assertEqual(book.snapshot().cash, D("97057"))
                            self.assertEqual(book.snapshot().positions,
                                             (("SPY", 60, D("2943")),))
                            self.assertIsNone(ledger.get(FRESH_KEY))
                        finally:
                            if owner is not None:
                                owner.close()
                            book.close()
                            ledger.close()

    def test_healthy_terminal_control_settles_once(self):
        """Same fixture without death: the legacy path is not universally vetoed."""
        for status in ("CANCELLED", "EXPIRED"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                crash_during_book_write(root, status, should_crash=False)
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    state = book.snapshot()
                    self.assertEqual(state.cash, D("97057"))
                    self.assertEqual(state.reserved_cash, D("0"))
                    self.assertEqual(state.positions, (("SPY", 60, D("2943")),))
                    self.assertFalse(state.halted)
                    self.assertEqual(ledger.get(KEY).status, status)
                    self.assertEqual(ledger.get(KEY).filled, 60)
                    self.assertEqual(len(ledger.fills(KEY)), 2)
                    settled_order = ledger.get(KEY)
                    settled_receipts = ledger.fills(KEY)
                    # There is no unresolved obligation. Reopening and repeating
                    # sync must not charge or release the terminal order again.
                    venue = PaperBrokerAdapter()
                    manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                    with patch.object(venue, "dispatch",
                                      side_effect=AssertionError("redispatch")) as dispatch:
                        for moment in (at(4), at(5)):
                            manager.sync(now=moment)
                            self.assertEqual(book.snapshot(), state)
                            self.assertEqual(ledger.get(KEY), settled_order)
                            self.assertEqual(ledger.fills(KEY), settled_receipts)
                        dispatch.assert_not_called()
                finally:
                    book.close()
                    ledger.close()
                book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                           storage_mode="reopen")
                ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                try:
                    self.assertEqual(book.snapshot(), state)
                    self.assertEqual(ledger.get(KEY), settled_order)
                    self.assertEqual(ledger.fills(KEY), settled_receipts)
                    self.assertIsNone(ledger.get(FRESH_KEY))
                finally:
                    book.close()
                    ledger.close()

    def _assert_fatal_admission_refused(self, book, ledger, before, moment):
        """Test observation and admission gates independently on an already-FATAL book."""
        venue = PaperBrokerAdapter()
        manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
        with patch.multiple(
                venue, account_snapshot=DEFAULT, positions=DEFAULT,
                open_orders=DEFAULT, order_status=DEFAULT,
                order_by_client=DEFAULT, fills=DEFAULT) as reads:
            with self.assertRaisesRegex(ValueError, "^RECONCILIATION_GUARDED$"):
                reconcile(book, ledger, venue, at=moment)
            for read in reads.values():
                read.assert_not_called()
        # Neither certificate is an observation or recovery authorization.
        # A forged CLEAN must not bypass the persisted halt.
        unclean = Reconciliation("FATAL", SESSION, moment, (),
                                   before.cash, D("100000"), 0)
        asserted_clean = Reconciliation("CLEAN", SESSION, moment, (),
                                         before.cash, before.cash, 0)
        with patch.object(venue, "dispatch",
                          side_effect=AssertionError("unexpected dispatch")) as dispatch, \
                patch.object(venue, "cancel",
                             side_effect=AssertionError("unexpected cancel")) as cancel:
            for cert, error in ((unclean, "STALE_OR_UNCLEAN_RECONCILIATION"),
                                (asserted_clean, "PAPER_BOOK_HALTED")):
                with self.assertRaisesRegex(ValueError, "^" + error + "$"):
                    manager.execute_entry(plan(FRESH_KEY), account(before.cash),
                                          recon=cert, now=moment, reconciled=True)
            dispatch.assert_not_called()
            cancel.assert_not_called()
        self.assertIsNone(ledger.get(FRESH_KEY))
        self.assertEqual(book.snapshot(), replace(before, halted=True))
        self.assertEqual(book._guard_state()[0], "FATAL")

    def test_cold_asserted_receipts_do_not_authorize_legacy_repair(self):
        """Matching readbacks are not independent durable recovery evidence.

        Characterize legacy containment only; do not use reconstructed venue
        assertions as authentication or a substitute for a protected operation
        receipt. A future authenticated settlement-only owner must have its
        own positive recovery test.
        """
        for status in ("CANCELLED", "EXPIRED"):
            for variant in ("matching", "missing", "changed_fee"):
                with self.subTest(status=status, variant=variant), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    child = subprocess.run(
                        [sys.executable, str(Path(__file__).resolve()), "--crash", tmp, status],
                        capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                    book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                               storage_mode="reopen")
                    ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                    try:
                        before = book.snapshot()
                        self.assertEqual(before.cash, D("98038"))
                        self.assertEqual(before.reserved_cash, D("3008"))
                        self.assertEqual(before.positions, (("SPY", 40, D("1962")),))
                        accepted = ledger.fills(KEY)
                        order = ledger.get(KEY)
                        self.assertEqual(order.filled, 60)
                        self.assertEqual(len(accepted), 2)
                        original_orders = ledger.orders()
                        original_ledger_rows = ledger._transaction_rows()
                        terminal = BrokerOrderView(order.broker_order_id, KEY, "SPY",
                                                   "BUY", 100, D("50"), status,
                                                   60, D("49"))
                        receipts = (
                            FillEvent("test-partial", order.broker_order_id, KEY,
                                      "SPY", "BUY", 40, D("49"), D("2"), at(1)),
                            FillEvent("mixed-terminal-interrupted", order.broker_order_id,
                                      KEY, "SPY", "BUY", 20, D("49"), D("1"), at(2)),
                        )
                        if variant == "missing":
                            receipts = receipts[:1]
                        elif variant == "changed_fee":
                            receipts = (receipts[0], replace(receipts[1], fee=D("2")))
                        venue = PaperBrokerAdapter()
                        manager = PaperOrderManager(book=book, ledger=ledger, adapter=venue)
                        self.assertTrue(before.halted)
                        self.assertEqual(book._guard_state()[0], "CHECKING")
                        # Matching venue assertions cannot acquire the dead
                        # owner's CHECKING token. The first refusal latches
                        # FATAL; subsequent legacy sync reaches the receipt
                        # preflight but still cannot repair the book.
                        expected_error = (ValueError if variant == "matching" else RuntimeError)
                        first_message = ("TERMINAL_RECONCILIATION_OWNER_REQUIRED"
                                         if variant == "matching" else "SYNC_RECEIPT_DIVERGENCE")
                        repeat_message = ("TERMINAL_BUY_RESERVATION_DIVERGENCE"
                                          if variant == "matching" else "SYNC_RECEIPT_DIVERGENCE")
                        with patch.object(venue, "order_status", return_value=terminal), \
                                patch.object(venue, "order_by_client", return_value=terminal), \
                                patch.object(venue, "fills", return_value=receipts), \
                                patch.object(venue, "dispatch",
                                             side_effect=AssertionError("redispatch")) as dispatch, \
                                patch.object(venue, "cancel",
                                             side_effect=AssertionError("unexpected cancel")) as cancel:
                            for moment, message in ((at(4), first_message),
                                                    (at(5), repeat_message)):
                                with self.assertRaisesRegex(expected_error, "^" + message + "$"):
                                    manager.sync(now=moment)
                                self.assertEqual(book.snapshot(), replace(before, halted=True))
                                self.assertEqual(ledger.fills(KEY), accepted)
                                self.assertEqual(book._guard_state()[0], "FATAL")
                                self.assertEqual(ledger.orders(), original_orders)
                                self.assertEqual(ledger._transaction_rows(),
                                                 original_ledger_rows)
                            dispatch.assert_not_called()
                            cancel.assert_not_called()
                        self._assert_fatal_admission_refused(book, ledger, before, at(6))
                        self.assertEqual(ledger.orders(), original_orders)
                        self.assertEqual(ledger.fills(KEY), accepted)
                    finally:
                        book.close()
                        ledger.close()
                    book = OfflineReservations(root / "book.sqlite", session_id=SESSION,
                                               storage_mode="reopen")
                    ledger = OrderLedger(root / "orders.sqlite", session_id=SESSION)
                    try:
                        self.assertEqual(book.snapshot(), replace(before, halted=True))
                        self.assertEqual(book._guard_state()[0], "FATAL")
                        self.assertEqual(ledger.fills(KEY), accepted)
                        self._assert_fatal_admission_refused(book, ledger, before, at(7))
                        self.assertEqual(ledger.orders(), original_orders)
                        self.assertEqual(ledger.fills(KEY), accepted)
                        self.assertEqual(ledger._transaction_rows(), original_ledger_rows)
                    finally:
                        book.close()
                        ledger.close()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--crash":
        crash_during_book_write(Path(sys.argv[2]), sys.argv[3])
    elif len(sys.argv) == 6 and sys.argv[1] == "--terminal-cut":
        crash_during_book_write(Path(sys.argv[2]), sys.argv[3], should_crash=False,
                                cut=sys.argv[4], journal=sys.argv[5])
    else:
        unittest.main()
