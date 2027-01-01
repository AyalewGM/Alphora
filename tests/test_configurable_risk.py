"""Bounded operator-configurable PAPER risk policy regression tests.

No broker credentials, live orders, or automated trading.
"""
import tempfile
import sqlite3
from contextlib import closing
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

from alphora.risk import (
    BuyProposal, PaperAccount, RiskPolicy, DEFAULT_RISK_POLICY,
    validate_buy,
)
from alphora.decision import EntryCandidate, propose_entry
from alphora.reservations import OfflineReservations
from datetime import datetime, timezone


SESSION = "2026-11-02"


def account():
    return PaperAccount(D("100000"), D("100000"), D("100000"), D("0"), SESSION)


class ConfigurableRiskTests(unittest.TestCase):
    def test_default_policy_preserves_approved_baseline(self):
        self.assertEqual(DEFAULT_RISK_POLICY.risk_per_trade_fraction, D("0.005"))
        self.assertEqual(DEFAULT_RISK_POLICY.max_instrument_fraction, D("0.10"))
        proposal = BuyProposal("SPY", D("20"), D("500"), D("475"))
        self.assertTrue(validate_buy(account(), proposal,
                                     expected_session_id=SESSION).permitted)

    def test_explicit_tighter_only_policy_affects_risk_guard(self):
        # Approved ceilings are hard maximums. A caller may tighten them,
        # not authorize a $20k instrument or $1k planned loss.
        proposal = BuyProposal("SPY", D("20"), D("500"), D("475"))
        self.assertTrue(validate_buy(
            account(), proposal, expected_session_id=SESSION).permitted)
        self.assertEqual(validate_buy(account(), proposal,
            expected_session_id=SESSION,
            policy=RiskPolicy(D("0.0025"), D("0.10"))).reason,
            "TRADE_RISK_EXCEEDED")
        self.assertEqual(validate_buy(account(), proposal,
            expected_session_id=SESSION,
            policy=RiskPolicy(D("0.005"), D("0.05"))).reason,
            "INSTRUMENT_ALLOCATION_EXCEEDED")
        with self.assertRaisesRegex(ValueError, "INVALID_RISK_POLICY"):
            RiskPolicy(D("0.01"), D("0.20"))

    def test_malformed_or_out_of_range_policies_fail_closed(self):
        for risk, alloc in [
            (D("0"), D("0.1")), (D("0.021"), D("0.1")),
            (D("NaN"), D("0.1")), (D("0.005"), D("0")),
            (D("0.005"), D("1.01")), (D("0.005"), D("Infinity")),
            (D("0.01"), D("0.10")), (D("0.005"), D("0.20")),
            (0.005, D("0.1")), (D("0.005"), 0.1),
        ]:
            with self.subTest(risk=str(risk), allocation=str(alloc)):
                with self.assertRaisesRegex(ValueError, "INVALID_RISK_POLICY"):
                    RiskPolicy(risk, alloc)
        proposal = BuyProposal("SPY", D("1"), D("500"), D("475"))
        self.assertEqual(validate_buy(account(), proposal,
            expected_session_id=SESSION, policy=None).reason, "INVALID_RISK_POLICY")
        self.assertEqual(validate_buy(account(), proposal,
            expected_session_id=SESSION, mode="live",
            policy=RiskPolicy(D("0.005"), D("0.1"))).reason, "REAL_TRADING_DISABLED")

    def test_entry_sizing_uses_same_policy_as_final_guard(self):
        now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        c = EntryCandidate("SPY", D("50"), D("48"), now,
                           "WATCHLIST", "VERIFIED", D("50"), "SPY", True)
        kwargs = dict(as_of=now, expected_session_id=SESSION,
                      reserved_cash=D("0"), reconciled=True)
        self.assertEqual(propose_entry(account(), c, **kwargs).proposal.quantity, D("200"))
        tighter = RiskPolicy(D("0.0025"), D("0.05"))
        self.assertEqual(propose_entry(account(), c, policy=tighter,
                                       **kwargs).proposal.quantity, D("100"))
        with self.assertRaisesRegex(ValueError, "INVALID_RISK_POLICY"):
            RiskPolicy(D("0.01"), D("0.20"))
        self.assertFalse(propose_entry(account(), c, policy=None, **kwargs).permitted)

    def test_ledger_policy_is_pinned_across_restarts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.sqlite"
            policy = RiskPolicy(D("0.0025"), D("0.05"))
            proposal = BuyProposal("SPY", D("10"), D("500"), D("475"))
            with_policy = OfflineReservations(path, session_id=SESSION, policy=policy)
            reserved = with_policy.reserve_buy("large-paper", account(),
                                               proposal, reconciled=True)
            self.assertEqual(reserved.reserved_cash, D("5000"))
            with_policy.close()
            with self.assertRaisesRegex(ValueError, "BOOK_REOPEN_MISMATCH"):
                OfflineReservations(path, session_id=SESSION)
            reopened = OfflineReservations(path, session_id=SESSION,
                                          policy=RiskPolicy(D("0.002500"), D("0.0500")))
            self.assertEqual(reopened.snapshot(), reserved)
            reopened.close()

    def test_caller_policy_mutation_cannot_loosen_persisted_loss_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.sqlite"
            policy = RiskPolicy(daily_loss_fraction=D("0.01"))
            book = OfflineReservations(path, session_id=SESSION, policy=policy)
            try:
                proposal = BuyProposal("SPY", D("1"), D("50"), D("48"))
                before = book.reserve_buy("pending", account(), proposal,
                                          reconciled=True)
                object.__setattr__(policy, "daily_loss_fraction", D("0.02"))
                loss = replace(account(), equity=D("99000"), day_pnl=D("-1000"))
                observed = book.observe_daily_loss(loss, reconciled=True)
                self.assertEqual(observed, replace(before, halted=True))
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute(
                        "SELECT value FROM book_meta WHERE key='halted'"
                    ).fetchone(), ("1",))
            finally:
                book.close()
            cold = OfflineReservations(
                path, session_id=SESSION, storage_mode="reopen",
                policy=RiskPolicy(daily_loss_fraction=D("0.01")))
            try:
                self.assertEqual(cold.snapshot(), replace(before, halted=True))
                with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                    cold.reserve_buy("new", account(), proposal, reconciled=True)
            finally:
                cold.close()

    def test_warm_policy_pin_drift_refuses_observation_and_new_admission(self):
        for drift in ("persisted", "runtime"):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "book.sqlite"
                book = OfflineReservations(
                    path, session_id=SESSION,
                    policy=RiskPolicy(daily_loss_fraction=D("0.01")))
                try:
                    proposal = BuyProposal("SPY", D("1"), D("50"), D("48"))
                    before = book.reserve_buy("pending", account(), proposal,
                                              reconciled=True)
                    if drift == "persisted":
                        with closing(sqlite3.connect(path)) as db:
                            db.execute("UPDATE book_meta SET value=? WHERE key='risk_policy'",
                                       (RiskPolicy().fingerprint(),))
                            db.commit()
                    else:
                        object.__setattr__(book._policy, "daily_loss_fraction", D("0.02"))
                    with self.assertRaisesRegex(ValueError, "^BOOK_POLICY_UNVERIFIED$"):
                        book.observe_daily_loss(account(), reconciled=True)
                    with self.assertRaisesRegex(ValueError, "^BOOK_POLICY_UNVERIFIED$"):
                        book.reserve_buy("new", account(), proposal, reconciled=True)
                    for fence in (book.local_dispatch_fence, book.local_new_sell_intent_fence):
                        with self.assertRaisesRegex(ValueError, "^BOOK_POLICY_UNVERIFIED$"):
                            with fence():
                                self.fail("unverified policy entered admission fence")
                        self.assertFalse(book._db.in_transaction)
                    self.assertEqual(book.snapshot(), before)
                finally:
                    book.close()

    def test_explicit_bound_policy_refuses_missing_or_untrusted_pin(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "book.sqlite"
                policy = RiskPolicy(daily_loss_fraction=D("0.01"))
                owner = OfflineReservations(path, session_id=SESSION, policy=policy)
                try:
                    self.assertEqual(owner._db.execute(
                        "PRAGMA journal_mode=" + journal).fetchone(), (journal.lower(),))
                    proposal = BuyProposal("SPY", D("1"), D("50"), D("48"))
                    before = owner.reserve_buy("pending", account(), proposal,
                                               reconciled=True)
                    bound = OfflineReservations._from_bound_connection(
                        owner._db, session_id=SESSION, policy=policy)
                    self.assertIsNot(bound._policy, policy)
                    self.assertFalse(owner._db.in_transaction)
                    with owner._write():
                        self.assertEqual(bound._effective_policy_locked().fingerprint(),
                                         owner._policy_fingerprint)
                    object.__setattr__(policy, "daily_loss_fraction", D("0.02"))
                    # A new binding uses its explicit expected policy, not the
                    # persisted row, even when the persisted policy is tighter.
                    wrong = OfflineReservations._from_bound_connection(
                        owner._db, session_id=SESSION, policy=policy)
                    for pin in (None, 7, "not-a-policy"):
                        with self.subTest(pin=pin):
                            bound._policy_fingerprint = pin
                            with owner._write():
                                with self.assertRaisesRegex(ValueError,
                                                            "^BOOK_POLICY_UNVERIFIED$"):
                                    bound._effective_policy_locked()
                    del bound._policy_fingerprint
                    for candidate in (bound, wrong):
                        with self.assertRaisesRegex(ValueError, "^BOOK_POLICY_UNVERIFIED$"):
                            candidate.reserve_buy("new", account(), proposal,
                                                  reconciled=True)
                        self.assertFalse(owner._db.in_transaction)
                    self.assertEqual(owner.snapshot(), before)
                finally:
                    owner.close()

    def test_warm_session_relabel_cannot_authorize_new_effects(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "book.sqlite"
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    self.assertEqual(book._db.execute(
                        "PRAGMA journal_mode=" + journal).fetchone(), (journal.lower(),))
                    proposal = BuyProposal("SPY", D("1"), D("50"), D("48"))
                    before = book.reserve_buy("pending", account(), proposal,
                                              reconciled=True)
                    other_session = "2026-11-03"
                    bound = OfflineReservations._from_bound_connection(
                        book._db, session_id=SESSION, policy=DEFAULT_RISK_POLICY)
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE book_meta SET value=? WHERE key='session_id'",
                                   (other_session,))
                        db.commit()
                    forged = replace(account(), session_id=other_session)
                    for candidate in (book, bound):
                        for action in (
                            candidate.snapshot,
                            candidate.begin_reconciliation,
                            lambda: candidate.reserve_buy("new", forged, proposal,
                                                          reconciled=True),
                            lambda: candidate.observe_daily_loss(forged, reconciled=True),
                        ):
                            with self.assertRaisesRegex(ValueError,
                                                        "^BOOK_SESSION_UNVERIFIED$"):
                                action()
                            self.assertFalse(book._db.in_transaction)
                        for fence in (candidate.local_dispatch_fence,
                                      candidate.local_new_sell_intent_fence,
                                      candidate._local_bulk_venue_fence):
                            with self.assertRaisesRegex(ValueError,
                                                        "^BOOK_SESSION_UNVERIFIED$"):
                                with fence():
                                    self.fail("relabeled session entered venue fence")
                            self.assertFalse(book._db.in_transaction)
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE book_meta SET value=? WHERE key='session_id'",
                                   (SESSION,))
                        db.commit()
                    self.assertEqual(book.snapshot(), before)
                    token = book.begin_reconciliation()
                    self.assertIsNotNone(token)
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE book_meta SET value=? WHERE key='session_id'",
                                   (other_session,))
                        db.commit()
                    with self.assertRaisesRegex(ValueError, "^BOOK_SESSION_UNVERIFIED$"):
                        book.finish_reconciliation(token, fatal=False)
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE book_meta SET value=? WHERE key='session_id'",
                                   (SESSION,))
                        db.commit()
                    self.assertEqual(book.snapshot(), replace(before, halted=True))
                finally:
                    book.close()
                cold = OfflineReservations(path, session_id=SESSION, storage_mode="reopen")
                try:
                    self.assertEqual(cold.snapshot(), replace(before, halted=True))
                finally:
                    cold.close()

    def test_default_book_still_rejects_above_approved_cap(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.sqlite"
            book = OfflineReservations(path, session_id=SESSION)
            proposal = BuyProposal("SPY", D("40"), D("500"), D("475"))
            with self.assertRaisesRegex(ValueError, "RISK_VETO:TRADE_RISK_EXCEEDED"):
                book.reserve_buy("large-paper", account(), proposal, reconciled=True)
            self.assertEqual(book.snapshot().reserved_cash, D("0"))
            book.close()


if __name__ == "__main__":
    unittest.main()
