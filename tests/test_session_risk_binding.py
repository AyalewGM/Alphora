"""Actual checkpoint and risk guard with synthetic non-genesis book views."""
from dataclasses import replace
from datetime import date, timedelta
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
