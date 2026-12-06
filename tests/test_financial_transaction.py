"""Actual book and ledger on one connection; no manager, venue or dispatch."""
import json
from dataclasses import replace
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._financial_transaction import FinancialTransactionError, _financial_write
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora._genesis_admission import (_GenesisBuyIntent, _admit_genesis_buy_fixture,
                                       _verify_genesis_buy, _inspect_genesis_ack_fixture,
                                       _inspect_genesis_cancel_fixture)
from alphora.orders import LedgerIntegrityError, OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import equity_epoch_snapshot

SESSION = "2026-11-02"
NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
OID = "a" * 64
TOKEN = "b" * 32


class SharedFinancialWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "shared.sqlite"
        self.book = OfflineReservations(self.path, session_id=SESSION)
        self.ledger = OrderLedger(self.path, session_id=SESSION)
        # Fixture-only binding; not a production owner constructor.
        self.book.close()
        self.book._db = self.ledger._db
        self.db = self.ledger._db
        self.addCleanup(self.ledger.close)
        self.snapshots = {"ledger": self.ledger._transaction_rows,
                          "book": self.book._transaction_rows}

    def create(self, tx):
        return tx.apply("ledger", self.ledger._create_locked, OID,
                        symbol="SPY", side="BUY", qty=100, limit_price=D("50"),
                        stop_price=D("48"), now=NOW)

    def guard(self, tx):
        return tx.apply("book", self.book._persist_guard, "CHECKING", TOKEN)

    def assert_reopened_empty(self):
        reader = sqlite3.connect(self.path)
        try:
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM orders").fetchone(), (0,))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM order_events").fetchone(), (0,))
            self.assertEqual(reader.execute("SELECT state,token FROM reconciliation_guard").fetchone(),
                             ("CLEAR", None))
            self.assertEqual(D(reader.execute(
                "SELECT value FROM book_meta WHERE key='cash'").fetchone()[0]), D("100000"))
        finally:
            reader.close()

    def test_combined_ledger_rejects_standalone_writes_under_lock(self):
        # Both the original handle and a separately reopened handle must
        # reject public financial writes on the combined store. The private
        # owner path remains available for the synthetic integration fixture.
        other = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        before = self.ledger._transaction_rows()
        for writer in (self.ledger, other):
            with self.assertRaisesRegex(
                    LedgerIntegrityError, "COMBINED_LEDGER_OWNER_REQUIRED"):
                writer.create(OID, symbol="SPY", side="BUY", qty=100,
                              limit_price=D("50"), stop_price=D("48"), now=NOW)
            self.assertFalse(writer._db.in_transaction)
            self.assertEqual(writer._transaction_rows(), before)
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
        created = self.ledger._transaction_rows()
        for writer in (self.ledger, other):
            with self.assertRaisesRegex(
                    LedgerIntegrityError, "COMBINED_LEDGER_OWNER_REQUIRED"):
                writer.mark_sent(OID, now=NOW, require_dispatch_slot=True)
            self.assertFalse(writer._db.in_transaction)
            self.assertEqual(writer._transaction_rows(), created)
            self.assertEqual(writer.get(OID).status, "CREATED")
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("ledger", self.ledger._mark_sent_locked, OID,
                     now=NOW, require_dispatch_slot=True)
        self.assertEqual(other.get(OID).status, "SENT")

    def test_combined_book_fences_financial_writes_but_preserves_safety(self):
        other = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), D("50"), D("48"))
        before = self.book._transaction_rows()
        for writer in (self.book, other):
            with self.assertRaisesRegex(ValueError, "COMBINED_BOOK_OWNER_REQUIRED"):
                writer.reserve_buy(OID, account, proposal, reconciled=True)
            self.assertFalse(writer._db.in_transaction)
            self.assertEqual(writer._transaction_rows(), before)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("book", self.book._reserve_genesis_buy_locked,
                     OID, account, proposal, reconciled=True)
            self.create(tx)
        reserved = self.book._transaction_rows()
        ledger_before = self.ledger._transaction_rows()
        for writer in (self.book, other):
            actions = (
                lambda: writer.reserve_buy(OID, account, proposal, reconciled=True),
                lambda: writer.record_hypothetical_fill(OID, "fill", 1, D("50")),
                lambda: writer.record_hypothetical_sell("sell", "SPY", 1, D("50"),
                                                        allow_halted=True),
                lambda: writer.cancel_remaining(OID),
                lambda: writer._recover_terminal_buy_fill_batch(
                    OID, (object(),), expected_order=None),
                lambda: writer.preflight_buy_fill_batch(
                    OID, (object(),), expected_order=None),
                lambda: writer.preflight_sell_fill_batch((object(),)),
            )
            for action in actions:
                with self.assertRaisesRegex(ValueError, "COMBINED_BOOK_OWNER_REQUIRED"):
                    action()
                self.assertFalse(writer._db.in_transaction)
                self.assertEqual(writer._transaction_rows(), reserved)
                self.assertEqual(self.ledger._transaction_rows(), ledger_before)
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        loss = PaperAccount(D("98000"), D("100000"), D("100000"),
                            D("-2000"), SESSION)
        self.assertTrue(other.observe_daily_loss(loss, reconciled=True).halted)
        self.assertFalse(other.finish_reconciliation(token, fatal=False))
        self.assertTrue(self.book.terminal_halted())
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger._transaction_rows(), ledger_before)
        self.assertTrue(other.finish_reconciliation(None, fatal=True))
        self.assertEqual(self.book._guard_state(), ("FATAL", None))

    def test_safety_only_writes_reject_sibling_trigger_and_preserve_guard(self):
        other = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        book_before = self.book._raw_transaction_rows()
        ledger_before = self.ledger._transaction_rows()
        cases = (
            ("AFTER UPDATE OF value ON book_meta WHEN NEW.key='halted' "
             "BEGIN UPDATE ledger_meta SET value='2026-11-03' "
             "WHERE key='session_id'; END",
             other.halt, "PAPER_BOOK_HALT_WRITE_MISMATCH"),
            ("AFTER UPDATE ON reconciliation_guard WHEN NEW.state='FATAL' "
             "BEGIN UPDATE orders SET qty=99; END",
             lambda: other.finish_reconciliation(None, fatal=True),
             "RECONCILIATION_GUARD_WRITE_MISMATCH"),
        )
        for ddl, action, error in cases:
            with self.subTest(error=error):
                self.db.execute("CREATE TRIGGER safety_fault " + ddl)
                try:
                    with self.assertRaisesRegex(ValueError, error):
                        action()
                    self.assertFalse(other._db.in_transaction)
                    self.assertEqual(self.book._raw_transaction_rows(), book_before)
                    self.assertEqual(self.ledger._transaction_rows(), ledger_before)
                    self.assertEqual(self.book._guard_state(), ("CHECKING", token))
                finally:
                    self.db.execute("DROP TRIGGER safety_fault")
        # An already committed quarantine must survive the rejected writes.
        # Once the fault is removed, independent safety persistence succeeds.
        other.halt()
        self.assertTrue(other.finish_reconciliation(None, fatal=True))
        self.assertTrue(self.book.terminal_halted())
        self.assertEqual(self.book._guard_state(), ("FATAL", None))
        self.assertEqual(self.ledger._transaction_rows(), ledger_before)

    def test_caught_component_error_poison_and_retry(self):
        self.db.execute("CREATE TRIGGER fault BEFORE INSERT ON order_events "
                        "BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.guard(tx)
                with self.assertRaises(LedgerIntegrityError):
                    self.create(tx)
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    self.guard(tx)
        self.assert_reopened_empty()
        self.db.execute("DROP TRIGGER fault")
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(self.create(tx).status, "CREATED")
            self.guard(tx)
        self.assertEqual(self.ledger.get(OID).status, "CREATED")
        self.assertEqual(self.book._guard_state(), ("CHECKING", TOKEN))
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            self.guard(tx)

    def test_owner_read_only_check_cannot_refresh_or_commit_mutations(self):
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(tx.check(self.book._guard_state), ("CLEAR", None))
        for kind in ("book", "ledger", "net_zero", "exception", "nested"):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    with _financial_write(self.db, self.snapshots) as tx:
                        self.create(tx)

                        def compare():
                            if kind == "book":
                                self.db.execute(
                                    "UPDATE reconciliation_guard SET state='FATAL',token=NULL")
                            elif kind == "ledger":
                                self.db.execute("UPDATE orders SET qty=99")
                            elif kind == "net_zero":
                                self.db.execute("UPDATE orders SET qty=qty")
                            elif kind == "exception":
                                raise ValueError("comparison failed")
                            else:
                                tx.check(self.book._guard_state)

                        with self.assertRaises((FinancialTransactionError, ValueError)):
                            tx.check(compare)
                        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                            self.guard(tx)
                self.assertFalse(self.db.in_transaction)
                self.assert_reopened_empty()
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
            self.assertEqual(tx.check(self.ledger._select_one_locked, OID).qty, 100)
        self.assertEqual(self.ledger.get(OID).qty, 100)
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            tx.check(self.book._guard_state)

    def test_actual_sibling_mutation_in_both_directions(self):
        fixtures = (
            ("AFTER INSERT ON orders BEGIN UPDATE reconciliation_guard "
             "SET state='FATAL',token=NULL; END", "book", (self.create,)),
            ("AFTER UPDATE ON reconciliation_guard BEGIN UPDATE orders "
             "SET qty=99; END", "ledger", (self.create, self.guard)),
        )
        for ddl, component, actions in fixtures:
            with self.subTest(component=component):
                self.db.execute("CREATE TRIGGER fault " + ddl)
                before = (self.book._raw_transaction_rows(),
                          self.ledger._transaction_rows())
                try:
                    with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                        with _financial_write(self.db, self.snapshots) as tx:
                            for action in actions[:-1]:
                                action(tx)
                            # The guard primitive detects trigger side effects
                            # before the owner can compare the sibling ledger.
                            if component == "ledger":
                                with self.assertRaisesRegex(
                                        ValueError, "^RECONCILIATION_GUARD_WRITE_MISMATCH$"):
                                    actions[-1](tx)
                            else:
                                with self.assertRaisesRegex(
                                        FinancialTransactionError, "MISMATCH:" + component):
                                    actions[-1](tx)
                            with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                                self.guard(tx)
                    self.assertFalse(self.db.in_transaction)
                    self.assert_reopened_empty()
                    self.assertEqual((self.book._raw_transaction_rows(),
                                      self.ledger._transaction_rows()), before)
                finally:
                    self.db.execute("DROP TRIGGER fault")

    def test_initial_guard_failure_does_not_claim_durable_quarantine(self):
        other = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
        before = (self.book._raw_transaction_rows(),
                  self.ledger._transaction_rows())
        self.assertEqual(other._guard_state(), ("CLEAR", None))
        self.db.execute("CREATE TRIGGER initial_guard_fault "
                        "AFTER UPDATE ON reconciliation_guard "
                        "WHEN NEW.state='CHECKING' "
                        "BEGIN UPDATE orders SET qty=99; END")
        try:
            with self.assertRaisesRegex(ValueError,
                                        "^RECONCILIATION_GUARD_WRITE_MISMATCH$"):
                other.begin_reconciliation()
            self.assertFalse(other._db.in_transaction)
            # No guard was committed. A dispatcher must treat the exception
            # as a veto, not infer safety from the still-CLEAR persisted state.
            self.assertEqual(other._guard_state(), ("CLEAR", None))
            reader = sqlite3.connect(self.path)
            try:
                self.assertEqual(reader.execute(
                    "SELECT state,token FROM reconciliation_guard").fetchone(),
                    ("CLEAR", None))
                self.assertEqual(reader.execute(
                    "SELECT qty FROM orders").fetchall(), [(100,)])
            finally:
                reader.close()
            self.assertEqual((other._raw_transaction_rows(),
                              self.ledger._transaction_rows()), before)
        finally:
            self.db.execute("DROP TRIGGER initial_guard_fault")
        token = other.begin_reconciliation()
        self.assertIsNotNone(token)
        self.assertEqual(self.book._guard_state(), ("CHECKING", token))

    def test_final_check_rejects_late_write_and_nested_owner(self):
        with self.assertRaisesRegex(FinancialTransactionError, "MISMATCH:book"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.create(tx)
                self.db.execute("UPDATE reconciliation_guard SET state='FATAL',token=NULL")
        self.assert_reopened_empty()
        with _financial_write(self.db, self.snapshots) as tx:
            with self.assertRaisesRegex(FinancialTransactionError, "NESTED"):
                with _financial_write(self.db, self.snapshots):
                    self.fail("nested owner entered")
            self.create(tx)
        self.assertEqual(self.ledger.get(OID).qty, 100)

    def bind_checkpoint_fixture(self):
        # Fresh synthetic fixture only: this is not a runtime enrollment gate.
        store = SessionEquityCheckpoint(self.db)
        store.bootstrap(SESSION, D("100000"), "c" * 64, proven_new_book=True)
        identity = dict(authority_id="d" * 64, account_digest="e" * 64,
                        generation=1)
        def read():
            return equity_epoch_snapshot(self.db, **identity)
        self.snapshots["equity"] = read
        return store, read

    def test_pinned_risk_comparison_and_actual_reservation_share_owner(self):
        # Synthetic composition only; no venue dispatch or runtime authority.
        from datetime import timedelta
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_risk_binding import (
            canonical_mark_vector_receipt, canonical_paper_buy_cost_intent_receipt,
            revalidate_locked_book_enrolled_buy_inputs)

        store, read = self.bind_checkpoint_fixture()
        identity = dict(authority_id="d" * 64, account_digest="e" * 64,
                        generation=1)
        opening = NOW - timedelta(minutes=30)
        closing = opening + timedelta(hours=6, minutes=30)
        published = opening - timedelta(days=1)
        day = NOW.date()
        calendar = inspect_session_calendar(
            (VenueDay(day, "REGULAR", opening, closing, published),),
            venue_mic="XNYS", start=day, end=day, source="synthetic",
            revision="v1", license_claim="synthetic", as_of=published)
        marks = {"SPY": D("50")}
        source = "f" * 64
        observed = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = canonical_mark_vector_receipt(
            session_id=SESSION, observed_at=observed, source_receipt=source,
            marks=marks)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt=digest, expected_revision=0,
                     reconciled=True, marks_verified=True)
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), D("50"), D("48"))
        enrollment = dict(order_id=OID, enrollment_digest="1" * 64,
                          fee_per_order=D(0), slippage_bps=D(0))

        def compare(**overrides):
            checkpoint = read()
            pin = canonical_paper_buy_cost_intent_receipt(
                expected=checkpoint, proposal=proposal, **enrollment)
            args = dict(identity, reservation_book=self.book, account=account,
                        marks=marks, proposal=proposal, source_receipt=source,
                        effective_policy=checkpoint.state.policy.risk_policy(),
                        expected_policy_receipt=checkpoint.state.policy_receipt,
                        expected_mark_receipt=digest, calendar=calendar,
                        expected_calendar_sha256=calendar.sha256,
                        expected_venue_mic="XNYS", read_clock=lambda: NOW,
                        observed_at=observed, expected_cost_intent_receipt=pin,
                        **enrollment)
            return revalidate_locked_book_enrolled_buy_inputs(
                self.db, checkpoint, **(args | overrides))

        before = self.book.snapshot()
        checkpoint = read()
        self.assertEqual([row[1] for row in self.db.execute(
            "PRAGMA database_list")], ["main"])
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_COST_INTENT_MISMATCH"):
            with _financial_write(self.db, self.snapshots):
                compare(expected_cost_intent_receipt="2" * 64)
        self.assertEqual(self.book.snapshot(), before)
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(compare(), checkpoint)
            tx.apply("book", self.book._reserve_genesis_buy_locked,
                     OID, account, proposal, reconciled=True)
            self.create(tx)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(OID).status, "CREATED")
        self.assertEqual(read(), checkpoint)
        # A formerly correct flat-account proposal is now stale.
        with self.assertRaisesRegex(ValueError, "SESSION_RISK_PROPOSAL_EXPOSURE_MISMATCH"):
            with _financial_write(self.db, self.snapshots):
                compare()
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(read(), checkpoint)
        self.assertEqual([row[1] for row in self.db.execute(
            "PRAGMA database_list")], ["main"])

    def test_actual_equity_sibling_fault_poison_and_reopen(self):
        store, read = self.bind_checkpoint_fixture()
        before = read()
        self.db.execute("CREATE TRIGGER fault AFTER INSERT ON orders BEGIN "
                        "UPDATE session_equity_checkpoint SET last_equity='99999'; END")
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.snapshots) as tx:
                tx.apply("equity", store.observe, session_id=SESSION,
                         equity=D("100000"), receipt="f" * 64,
                         expected_revision=0, reconciled=True, marks_verified=True)
                with self.assertRaisesRegex(FinancialTransactionError, "MISMATCH:equity"):
                    self.create(tx)
        self.assert_reopened_empty()
        self.assertEqual(read(), before)
        self.db.execute("DROP TRIGGER fault")
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt="f" * 64,
                     expected_revision=0, reconciled=True, marks_verified=True)
            self.create(tx)
        self.assertEqual(read().state.revision, 1)
        self.assertEqual(self.ledger.get(OID).status, "CREATED")

    def test_actual_equity_snapshot_rollback_and_loss_replay(self):
        store, read = self.bind_checkpoint_fixture()
        before = read()
        args = dict(session_id=SESSION, equity=D("98000"), receipt="f" * 64,
                    expected_revision=0, reconciled=True, marks_verified=True)
        with self.assertRaisesRegex(RuntimeError, "fixture rollback"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.assertTrue(tx.apply("equity", store.observe, **args).halted)
                self.guard(tx)
                raise RuntimeError("fixture rollback")
        self.assert_reopened_empty()
        self.assertEqual(read(), before)
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertTrue(tx.apply("equity", store.observe, **args).halted)
        halted = read()
        self.assertTrue(halted.state.halted)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, **args)
        self.assertEqual(read(), halted)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt="1" * 64,
                     expected_revision=halted.state.revision,
                     reconciled=True, marks_verified=True)
        self.assertTrue(read().state.halted)
        self.assertEqual(read().epoch_digest, before.epoch_digest)
        # This exercises checkpoint evidence only; no actual admission veto.

    def test_guard_only_delta_rejects_valid_looking_reservation_shrink(self):
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D("0"), SESSION)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("book", self.book._reserve_genesis_buy_locked,
                     OID, account, BuyProposal("SPY", D("100"), D("50"), D("48")),
                     reconciled=True)
            self.create(tx)
        before = self.book.snapshot()
        self.assertEqual(before.reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(OID).qty, 100)
        self.db.execute("CREATE TRIGGER fault AFTER UPDATE ON reconciliation_guard "
                        "BEGIN UPDATE buy_intents SET qty=99 WHERE id='" + OID + "'; END")
        with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
            with _financial_write(self.db, self.snapshots) as tx:
                with self.assertRaisesRegex(ValueError,
                                            "RECONCILIATION_GUARD_WRITE_MISMATCH"):
                    self.guard(tx)
        reader = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertEqual(reader.snapshot(), before)
            self.assertEqual(reader._guard_state(), ("CLEAR", None))
        finally:
            reader.close()
        self.assertEqual(self.ledger.get(OID).qty, 100)
        self.db.execute("DROP TRIGGER fault")
        with _financial_write(self.db, self.snapshots) as tx:
            self.guard(tx)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.book._guard_state(), ("CHECKING", TOKEN))

    def bind_replay_fixture(self, *, slippage_bps="0"):
        # Fresh synthetic shared DB only; existing runtime storage must not
        # be enrolled automatically. Combined venue mutations require the owner.
        replay = BoundedLocalReplay(self.path, account="shared-fixture",
                                    generation="genesis", max_events=8,
                                    slippage_bps=slippage_bps)
        with self.assertRaisesRegex(ValueError, "TRANSACTION_BINDING"):
            replay._enroll_locked(self.db)
        other = self.path.with_name("wrong.sqlite")
        with sqlite3.connect(other, isolation_level=None) as wrong:
            wrong.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaisesRegex(ValueError, "TRANSACTION_BINDING"):
                    replay._enroll_locked(wrong)
            finally:
                wrong.execute("ROLLBACK")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            replay._enroll_locked(self.db)
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self.snapshots["venue"] = lambda: replay._checkpoint_digest_in_transaction(self.db)
        return replay

    def dispatch_fixture(self, tx, replay):
        command = json.dumps(["dispatch", OID, "SPY", "BUY", 100, "50"],
                             separators=(",", ":"))
        return tx.apply("venue", replay._execute_in_transaction, self.db,
                        "dispatch-fixture", command, transition=False)

    def test_combined_replay_rejects_standalone_writes_under_lock(self):
        replay = self.bind_replay_fixture()
        other = BoundedLocalReplay(self.path, account="shared-fixture",
                                   generation="genesis", max_events=8)
        command = json.dumps(["dispatch", OID, "SPY", "BUY", 100, "50"],
                             separators=(",", ":"))

        def evidence():
            return (self.book._transaction_rows(),
                    self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture(),
                    tuple(self.db.execute("SELECT * FROM events ORDER BY seq")),
                    tuple(self.db.execute("SELECT * FROM enrollment ORDER BY id")))

        before = evidence()
        for writer in (replay, other):
            with self.assertRaisesRegex(ValueError, "COMBINED_REPLAY_OWNER_REQUIRED"):
                writer.execute_fixture("dispatch-fixture", command)
            with self.assertRaisesRegex(ValueError, "COMBINED_REPLAY_OWNER_REQUIRED"):
                with writer.transaction():
                    self.fail("standalone checkpoint transaction yielded")
            self.assertEqual(evidence(), before)
            self.assertEqual(writer.inspect_fixture().open_orders(), ())
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
            receipt = self.dispatch_fixture(tx, replay)
            self.assertTrue(receipt["accepted"])
        after = evidence()
        self.assertNotEqual(after, before)
        with self.assertRaisesRegex(ValueError, "COMBINED_REPLAY_OWNER_REQUIRED"):
            other.execute_fixture("dispatch-fixture", command)
        self.assertEqual(evidence(), after)
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(self.dispatch_fixture(tx, replay), receipt)
        self.assertEqual(evidence(), after)
        self.assertEqual(other.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))

    def test_actual_venue_ledger_rollback_and_receipt_replay(self):
        replay = self.bind_replay_fixture()
        before = replay.checkpoint_digest_fixture()
        # Acceptance and ledger intent remain provisional until owner commit.
        with self.assertRaisesRegex(RuntimeError, "abort fixture"):
            with _financial_write(self.db, self.snapshots) as tx:
                self.create(tx)
                self.assertTrue(self.dispatch_fixture(tx, replay)["accepted"])
                raise RuntimeError("abort fixture")
        self.assert_reopened_empty()
        self.assertEqual(replay.checkpoint_digest_fixture(), before)
        self.assertEqual(replay.inspect_fixture().open_orders(), ())
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
            receipt = self.dispatch_fixture(tx, replay)
            self.assertTrue(receipt["accepted"])
        self.assertEqual(self.ledger.get(OID).status, "CREATED")
        after = replay.checkpoint_digest_fixture()
        self.assertNotEqual(after, before)
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(self.dispatch_fixture(tx, replay), receipt)
        self.assertEqual(replay.checkpoint_digest_fixture(), after)
        # No accounting reservation, SENT/ACKED settlement or risk admission
        # is provided by this fixture. It is a physical transaction proof.

    def test_actual_venue_silent_fault_and_sibling_rollback(self):
        replay = self.bind_replay_fixture()
        before = replay.checkpoint_digest_fixture()
        for ddl in (
                "BEFORE INSERT ON events BEGIN SELECT RAISE(IGNORE); END",
                "BEFORE UPDATE ON enrollment BEGIN SELECT RAISE(IGNORE); END",
                "AFTER INSERT ON events BEGIN UPDATE orders SET qty=99; END"):
            with self.subTest(ddl=ddl):
                self.db.execute("CREATE TRIGGER fault " + ddl)
                with self.assertRaisesRegex(FinancialTransactionError, "UNUSABLE"):
                    with _financial_write(self.db, self.snapshots) as tx:
                        self.create(tx)
                        with self.assertRaises((ValueError, FinancialTransactionError,
                                                LedgerIntegrityError)):
                            self.dispatch_fixture(tx, replay)
                self.assert_reopened_empty()
                self.assertEqual(replay.checkpoint_digest_fixture(), before)
                self.db.execute("DROP TRIGGER fault")
        with _financial_write(self.db, self.snapshots) as tx:
            self.create(tx)
            self.assertTrue(self.dispatch_fixture(tx, replay)["accepted"])
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))

    def test_replay_transaction_binding_rejects_autocommit_and_wrong_store(self):
        replay = self.bind_replay_fixture()
        other_path = self.path.with_name("other-enrolled.sqlite")
        # Equal enrollment and initial digest deliberately do not prove that
        # the supplied connection belongs to the intended replay store.
        other = BoundedLocalReplay(other_path, account="shared-fixture",
                                   generation="genesis", max_events=8)
        other.enroll_new()
        before = replay.checkpoint_digest_fixture()
        self.assertEqual(other.checkpoint_digest_fixture(), before)
        command = json.dumps(["dispatch", OID, "SPY", "BUY", 100, "50"],
                             separators=(",", ":"))

        def assert_refused(db):
            with self.assertRaisesRegex(ValueError, "TRANSACTION_BINDING"):
                replay._checkpoint_digest_in_transaction(db)
            with self.assertRaisesRegex(ValueError, "TRANSACTION_BINDING"):
                replay._execute_in_transaction(db, "binding-test", command,
                                               transition=False)

        self.assertFalse(self.db.in_transaction)
        assert_refused(self.db)
        wrong = sqlite3.connect(other_path, isolation_level=None)
        try:
            wrong.execute("BEGIN IMMEDIATE")
            assert_refused(wrong)
            wrong.execute("COMMIT")
        finally:
            wrong.close()
        self.assertEqual(replay.checkpoint_digest_fixture(), before)
        self.assertEqual(other.checkpoint_digest_fixture(), before)
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertTrue(self.dispatch_fixture(tx, replay)["accepted"])
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))
        self.assertEqual(other.checkpoint_digest_fixture(), before)

    def test_genesis_reservation_ledger_venue_atomic_admission_fixture(self):
        replay = self.bind_replay_fixture()
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), D("50"), D("48"))
        before = replay.checkpoint_digest_fixture()

        def reserve(tx):
            return tx.apply("book", self.book._reserve_genesis_buy_locked,
                            OID, account, proposal, reconciled=True)

        def admit(tx):
            self.assertEqual(reserve(tx).reserved_cash, D("5000"))
            self.create(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, OID,
                     now=NOW, require_dispatch_slot=True)
            receipt = self.dispatch_fixture(tx, replay)
            self.assertTrue(receipt["accepted"])
            tx.apply("ledger", self.ledger._mark_acked_locked, OID,
                     receipt["broker_order_id"], now=NOW)
            return receipt

        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._reserve_genesis_buy_locked(
                OID, account, proposal, reconciled=True)
        for ddl in (
                "BEFORE INSERT ON buy_intents BEGIN SELECT RAISE(IGNORE); END",
                "AFTER INSERT ON buy_intents BEGIN UPDATE buy_intents SET qty=99; END",
                "BEFORE UPDATE ON orders WHEN NEW.status='ACKED' "
                "BEGIN SELECT RAISE(IGNORE); END"):
            # ACKED uses a later independent component write: its failure
            # must roll back the reservation and provisional venue receipt.
            self.db.execute("CREATE TRIGGER fault " + ddl)
            with self.assertRaises((ValueError, LedgerIntegrityError,
                                    FinancialTransactionError)):
                with _financial_write(self.db, self.snapshots) as tx:
                    admit(tx)
            self.assert_reopened_empty()
            self.assertEqual(self.book.snapshot().reserved_cash, D(0))
            self.assertEqual(replay.checkpoint_digest_fixture(), before)
            self.db.execute("DROP TRIGGER fault")
        with self.assertRaisesRegex(RuntimeError, "abort after ACK"):
            with _financial_write(self.db, self.snapshots) as tx:
                admit(tx)
                raise RuntimeError("abort after ACK")
        self.assert_reopened_empty()
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(replay.checkpoint_digest_fixture(), before)

        with _financial_write(self.db, self.snapshots) as tx:
            self.guard(tx)
        with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
            with _financial_write(self.db, self.snapshots) as tx:
                admit(tx)
        self.assertEqual(self.book._guard_state(), ("CHECKING", TOKEN))
        self.assertEqual(replay.checkpoint_digest_fixture(), before)
        self.assertFalse(self.book.finish_reconciliation(TOKEN, fatal=False))

        with _financial_write(self.db, self.snapshots) as tx:
            receipt = admit(tx)
        after = replay.checkpoint_digest_fixture()
        with _financial_write(self.db, self.snapshots) as tx:
            self.assertEqual(reserve(tx).reserved_cash, D("5000"))
            self.assertEqual(self.dispatch_fixture(tx, replay), receipt)
        self.assertEqual(replay.checkpoint_digest_fixture(), after)
        reader = OfflineReservations(self.path, session_id=SESSION)
        try:
            self.assertEqual(reader.snapshot().reserved_cash, D("5000"))
        finally:
            reader.close()
        self.assertEqual(self.ledger.get(OID).status, "ACKED")
        self.assertEqual(self.ledger.get(OID).broker_order_id,
                         receipt["broker_order_id"])
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))

    def genesis_intent(self, replay):
        return _GenesisBuyIntent(OID, SESSION, self.book._policy.fingerprint(),
                                 replay._enrollment, "SPY", 100, D("50"), D("48"))

    def test_checked_buy_fill_component_delta_and_rollback(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        _admit_genesis_buy_fixture(self.db, self.book, self.ledger, replay,
                                   intent, now=NOW)
        before = self.book._transaction_rows()
        identity = (intent.symbol, intent.qty, intent.price, intent.stop)

        def settle(tx, ident, qty):
            return tx.apply("book", self.book._record_checked_buy_fill_locked,
                            OID, ident, qty, D("49"), fee=D(0),
                            expected_order=identity)

        with self.assertRaisesRegex(ValueError, "BOOK_TRANSACTION_REQUIRED"):
            self.book._record_checked_buy_fill_locked(
                OID, "fill-1", 40, D("49"), fee=D(0), expected_order=identity)
        self.db.execute(
            "CREATE TRIGGER fault AFTER INSERT ON hypothetical_fills "
            "BEGIN UPDATE reconciliation_guard SET state='FATAL', token=NULL "
            "WHERE id=1; END")
        with self.assertRaisesRegex(ValueError, "BUY_FILL_WRITE_MISMATCH"):
            with _financial_write(self.db, self.snapshots) as tx:
                settle(tx, "fill-1", 40)
        self.assertEqual(self.book._transaction_rows(), before)
        self.db.execute("DROP TRIGGER fault")

        # Exercise partial/full and exact retry, but never commit a
        # component-only settlement without the matching venue and ledger.
        with self.assertRaisesRegex(RuntimeError, "component-only rollback"):
            with _financial_write(self.db, self.snapshots) as tx:
                partial = settle(tx, "fill-1", 40)
                self.assertEqual(partial.cash, D("98040"))
                self.assertEqual(partial.reserved_cash, D("3000"))
                self.assertEqual(settle(tx, "fill-1", 40), partial)
                complete = settle(tx, "fill-2", 60)
                self.assertEqual(complete.cash, D("95100"))
                self.assertEqual(complete.reserved_cash, D(0))
                raise RuntimeError("component-only rollback")
        self.assertEqual(self.book._transaction_rows(), before)
        self.assertEqual(self.ledger.get(OID).status, "ACKED")


    def test_genesis_full_buy_settlement_is_atomic_and_exact_retry(self):
        from datetime import timedelta
        from alphora._genesis_admission import _settle_genesis_full_buy_fixture

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        _admit_genesis_buy_fixture(self.db, self.book, self.ledger, replay,
                                   intent, now=NOW)
        at = NOW + timedelta(seconds=1)

        def settle(mark=D("49"), when=at):
            return _settle_genesis_full_buy_fixture(
                self.db, self.book, self.ledger, replay, intent, mark=mark, at=when)

        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        # Fail after the venue and ledger have already been provisionally
        # updated. The owner must roll back every component, not only cash.
        with patch.object(self.book, "_record_checked_buy_fill_locked",
                          side_effect=RuntimeError("injected settlement failure")):
            with self.assertRaisesRegex(RuntimeError, "injected settlement failure"):
                settle()
        self.assertEqual(evidence(), before)
        self.assertEqual(self.ledger.get(OID).status, "ACKED")
        with self.assertRaises(FinancialTransactionError):
            settle(D("48"))
        self.assertEqual(evidence(), before)
        fill = settle()
        self.assertEqual((fill.qty, fill.price, fill.fee), (100, D("49"), D(0)))
        state = self.book.snapshot()
        self.assertEqual((state.cash, state.reserved_cash, state.positions),
                         (D("95100"), D(0), (("SPY", 100, D("4900")),)))
        self.assertEqual(self.ledger.get(OID).status, "FILLED")
        self.assertEqual(len(self.ledger.fills(OID)), 1)
        after = evidence()
        changes = self.db.total_changes
        self.assertEqual(settle(), fill)
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(evidence(), after)
        with self.assertRaises(FinancialTransactionError):
            settle(D("49.50"))
        with self.assertRaises(FinancialTransactionError):
            settle(when=at + timedelta(seconds=1))
        self.assertEqual(evidence(), after)
        reader = sqlite3.connect(self.path)
        try:
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM events").fetchone(), (2,))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM hypothetical_fills").fetchone(), (1,))
            self.assertEqual(D(reader.execute("SELECT value FROM book_meta WHERE key='cash'")
                               .fetchone()[0]), D("95100"))
        finally:
            reader.close()

    def test_genesis_full_buy_settlement_reopened_retry(self):
        # Exercise durable receipt verification with fresh component instances,
        # rather than only observing rows from a second SQLite reader.
        from datetime import timedelta
        from alphora._genesis_admission import _settle_genesis_full_buy_fixture

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        _admit_genesis_buy_fixture(self.db, self.book, self.ledger, replay,
                                   intent, now=NOW)
        at = NOW + timedelta(seconds=1)
        fill = _settle_genesis_full_buy_fixture(
            self.db, self.book, self.ledger, replay, intent, mark=D("49"), at=at)

        book = OfflineReservations(self.path, session_id=SESSION)
        ledger = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(ledger.close)
        book.close()
        book._db = ledger._db
        db = ledger._db
        fresh_replay = BoundedLocalReplay(self.path, account="shared-fixture",
                                         generation="genesis", max_events=8)
        fresh_intent = _GenesisBuyIntent(
            OID, SESSION, book._policy.fingerprint(), fresh_replay._enrollment,
            "SPY", 100, D("50"), D("48"))
        self.assertEqual(fresh_intent, intent)

        def evidence():
            return (book._transaction_rows(), ledger._transaction_rows(),
                    fresh_replay.checkpoint_digest_fixture())

        before = evidence()
        changes = db.total_changes
        result = _settle_genesis_full_buy_fixture(
            db, book, ledger, fresh_replay, fresh_intent, mark=D("49"), at=at)
        self.assertEqual(result, fill)
        self.assertEqual(db.total_changes, changes)
        self.assertEqual(evidence(), before)
        with self.assertRaises(FinancialTransactionError):
            _settle_genesis_full_buy_fixture(
                db, book, ledger, fresh_replay, fresh_intent,
                mark=D("49.50"), at=at)
        self.assertEqual(evidence(), before)
        self.assertFalse(db.in_transaction)
        self.assertEqual(ledger.get(OID).status, "FILLED")
        self.assertEqual((book.snapshot().cash, book.snapshot().reserved_cash),
                         (D("95100"), D(0)))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone(), (2,))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM hypothetical_fills").fetchone(), (1,))

    def test_legacy_dispatch_rejects_checkpoint_bearing_split_store(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from alphora.broker.manager import PaperOrderManager

        book = OfflineReservations(self.path.with_name("legacy-book.sqlite"),
                                   session_id=SESSION)
        ledger = OrderLedger(self.path.with_name("legacy-ledger.sqlite"),
                             session_id=SESSION)
        self.addCleanup(book.close)
        self.addCleanup(ledger.close)
        adapter = SimpleNamespace(mode="paper", dispatch=Mock())
        manager = PaperOrderManager(book=book, ledger=ledger, adapter=adapter)
        manager._require_legacy_dispatch_layout()
        before = (book._transaction_rows(), ledger._transaction_rows())
        for db in (book._db, ledger._db):
            for name in ("session_equity_marks", "book_equity_enrollment"):
                with self.subTest(name=name):
                    db.execute(f"CREATE TABLE {name}(dummy INTEGER)")
                    try:
                        manager._require_legacy_runtime()
                        for attempt in (
                            lambda: manager.execute_entry(None, None, recon=None,
                                                          now=NOW),
                            lambda: manager.execute_exit(None, symbol="SPY",
                                limit_price=D("50"), recon=None, now=NOW),
                            lambda: manager._send(None, now=NOW),
                        ):
                            with self.assertRaisesRegex(
                                    ValueError, "LEGACY_CHECKPOINT_DISPATCH_UNSUPPORTED"):
                                attempt()
                        self.assertEqual((book._transaction_rows(),
                                          ledger._transaction_rows()), before)
                        adapter.dispatch.assert_not_called()
                    finally:
                        db.execute(f"DROP TABLE {name}")

    def test_manager_shared_genesis_fixture_only_checked_owner(self):
        from alphora.broker.manager import PaperOrderManager

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        other = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(other.close)
        wrong = BoundedLocalReplay(self.path.with_name("wrong.sqlite"),
                                   account="shared-fixture", generation="genesis",
                                   max_events=8)
        nonzero = BoundedLocalReplay(self.path, account="shared-fixture",
                                     generation="genesis", max_events=8,
                                     slippage_bps="1")

        def admit(**changes):
            args = dict(book=self.book, ledger=self.ledger, replay=replay,
                        intent=intent, now=NOW)
            args.update(changes)
            return PaperOrderManager._admit_shared_genesis_fixture(**args)

        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        for changes in (dict(ledger=other), dict(replay=nonzero),
                        dict(now=NOW.replace(tzinfo=None))):
            with self.assertRaisesRegex(ValueError, "SHARED_GENESIS_BINDING_REQUIRED"):
                admit(**changes)
            self.assertEqual(evidence(), before)
        with self.assertRaises(ValueError):
            admit(replay=wrong)
        with self.assertRaises(FinancialTransactionError):
            admit(intent=replace(intent, session_id="2026-11-03"))
        self.assertEqual(evidence(), before)
        self.assertFalse(self.db.in_transaction)
        receipt = admit()
        self.assertTrue(receipt["accepted"])
        committed = evidence()
        self.assertEqual(admit(), receipt)
        self.assertEqual(evidence(), committed)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(OID).status, "ACKED")

    def test_explicit_shared_manager_entry_routes_witnessed_plan_to_owner(self):
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager
        from alphora.decision import EntryPlan, entry_intent_key
        from alphora.reconcile import Reconciliation

        replay = self.bind_replay_fixture()
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), D("50"), D("48"))
        key = entry_intent_key(SESSION, proposal, NOW)
        plan = EntryPlan(True, "SYNTHETIC", proposal, key, NOW)
        recon = Reconciliation("CLEAN", SESSION, NOW, (), D("100000"),
                               D("100000"), 0)

        def admit(**changes):
            args = dict(plan=plan, account=account, recon=recon, now=NOW,
                        reconciled=True)
            args.update(changes)
            return manager.execute_entry(**args)

        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        for changes in (dict(plan=replace(plan, observed_at=None)),
                        dict(now=NOW + timedelta(seconds=121),
                             recon=replace(recon, checked_at=NOW + timedelta(seconds=121))),
                        dict(fee_budget=D("0.01")),
                        dict(recon=replace(recon, status="WARN")),
                        dict(recon=replace(recon, book_cash=D("99999.99"))),
                        dict(recon=replace(recon, venue_cash=D("99999.99"))),
                        dict(recon=replace(recon, open_order_count=1)),
                        dict(recon=replace(recon, open_order_count=False)),
                        dict(recon=replace(recon, venue_cash=D("NaN"))),
                        dict(account=replace(account, cash=D("99999")))):
            with self.assertRaises((ValueError, FinancialTransactionError)):
                admit(**changes)
            self.assertEqual(evidence(), before)
            self.assertFalse(self.db.in_transaction)
        view = admit()
        self.assertEqual(view.client_order_id, key)
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))
        committed = evidence()
        self.assertEqual(admit(), view)
        self.assertEqual(admit(recon=replace(recon, open_order_count=1)), view)
        for invalid in (replace(recon, book_cash=D("99999.99")),
                        replace(recon, venue_cash=D("99999.99")),
                        replace(recon, open_order_count=2)):
            with self.assertRaises(FinancialTransactionError):
                admit(recon=invalid)
            self.assertEqual(evidence(), committed)
            self.assertFalse(self.db.in_transaction)
        for operation in (
                lambda: manager.execute_exit(None, symbol="SPY", limit_price=D("48"),
                                             recon=recon, now=NOW),
                lambda: manager.expire_session(at=NOW),
                lambda: manager.sync(now=NOW)):
            with self.assertRaisesRegex(ValueError,
                                        "SHARED_GENESIS_LIFECYCLE_UNSUPPORTED"):
                operation()
            self.assertEqual(evidence(), committed)
        self.assertTrue(self.book.finish_reconciliation(None, fatal=True))
        guarded = evidence()
        with self.assertRaises(FinancialTransactionError):
            admit()
        self.assertEqual(evidence(), guarded)

    def test_shared_manager_stale_clean_certificate_cannot_outrun_guard(self):
        """Guard commits after manager validation, before owner acquires writer."""
        from alphora.broker.manager import PaperOrderManager
        from alphora.decision import EntryPlan, entry_intent_key
        from alphora.reconcile import Reconciliation

        replay = self.bind_replay_fixture()
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        writer = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(writer.close)
        account = PaperAccount(D("100000"), D("100000"), D("100000"),
                               D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), D("50"), D("48"))
        key = entry_intent_key(SESSION, proposal, NOW)
        plan = EntryPlan(True, "SYNTHETIC", proposal, key, NOW)
        recon = Reconciliation("CLEAN", SESSION, NOW, (), D("100000"),
                               D("100000"), 0)
        owner = manager._admit_shared_genesis_fixture

        def evidence():
            return (self.book._raw_transaction_rows(),
                    self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        for guard in ("CHECKING", "FATAL"):
            with self.subTest(guard=guard):
                before = []

                def commit_guard_then_admit(**kwargs):
                    self.assertFalse(self.db.in_transaction)
                    if guard == "CHECKING":
                        self.assertIsNotNone(writer.begin_reconciliation())
                    else:
                        self.assertTrue(writer.finish_reconciliation(None, fatal=True))
                    self.assertEqual(self.book._guard_state()[0], guard)
                    before.append(evidence())
                    return owner(**kwargs)

                with patch.object(manager, "_admit_shared_genesis_fixture",
                                  side_effect=commit_guard_then_admit) as route:
                    with self.assertRaises((ValueError, FinancialTransactionError)):
                        manager.execute_entry(plan, account, recon=recon,
                                              now=NOW, reconciled=True)
                route.assert_called_once()
                self.assertEqual(len(before), 1)
                self.assertEqual(evidence(), before[0])
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(self.book._guard_state()[0], guard)
                self.assertIsNone(self.ledger.get(key))
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(replay.inspect_fixture().open_orders(), ())

    def test_shared_manager_risk_pin_and_actual_venue_admission(self):
        self._exercise_shared_manager_risk_pin(halt_before_admission=False)

    def test_committed_checkpoint_halt_survives_rejected_shared_manager_entry(self):
        self._exercise_shared_manager_risk_pin(halt_before_admission=True)

    def test_shared_manager_refuses_pre_source_schema_without_upgrade(self):
        self._exercise_shared_manager_risk_pin(halt_before_admission=False,
                                               old_schema=True)

    def _exercise_shared_manager_risk_pin(self, *, halt_before_admission,
                                          old_schema=False):
        from datetime import timedelta
        from alphora._genesis_admission import _GenesisRiskEvidence
        from alphora.broker.manager import PaperOrderManager
        from alphora.decision import EntryPlan, entry_intent_key
        from alphora.reconcile import Reconciliation
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_risk_binding import (
            canonical_mark_vector_receipt, canonical_paper_buy_cost_intent_receipt)

        replay = self.bind_replay_fixture()
        store, read = self.bind_checkpoint_fixture()
        opening = NOW - timedelta(minutes=30)
        published = opening - timedelta(days=1)
        day = NOW.date()
        calendar = inspect_session_calendar(
            (VenueDay(day, "REGULAR", opening, opening + timedelta(hours=6, minutes=30),
                      published),), venue_mic="XNYS", start=day, end=day,
            source="synthetic", revision="v1", license_claim="synthetic", as_of=published)
        observed = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        source = "f" * 64
        mark = D("50")
        digest = canonical_mark_vector_receipt(
            session_id=SESSION, observed_at=observed, source_receipt=source,
            marks={"SPY": mark})
        before_mark = read()
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt=digest, expected_revision=0,
                     reconciled=True, marks_verified=True)
        checkpoint = read()
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), SESSION)
        proposal = BuyProposal("SPY", D(100), mark, D("48"))
        key = entry_intent_key(SESSION, proposal, NOW)
        plan = EntryPlan(True, "SYNTHETIC", proposal, key, NOW)
        recon = Reconciliation("CLEAN", SESSION, NOW, (), D("100000"), D("100000"), 0)
        enrollment_digest = replay._risk_enrollment_digest()
        self.assertRegex(enrollment_digest, r"^[0-9a-f]{64}$")
        self.assertNotEqual(enrollment_digest, replay._genesis)
        reopened = BoundedLocalReplay(self.path, account="shared-fixture",
                                      generation="genesis", max_events=8)
        self.assertEqual(reopened._risk_enrollment_digest(), enrollment_digest)
        alternate = BoundedLocalReplay(self.path, account="shared-fixture",
                                       generation="other", max_events=8)
        self.assertNotEqual(alternate._risk_enrollment_digest(), enrollment_digest)
        with self.assertRaisesRegex(ValueError, "INVALID_SESSION_RECEIPT"):
            canonical_paper_buy_cost_intent_receipt(
                expected=checkpoint, proposal=proposal, order_id=key,
                enrollment_digest=replay._enrollment, fee_per_order=replay._fee,
                slippage_bps=replay._slippage)
        pin = canonical_paper_buy_cost_intent_receipt(
            expected=checkpoint, proposal=proposal, order_id=key,
            enrollment_digest=enrollment_digest, fee_per_order=replay._fee,
            slippage_bps=replay._slippage)
        evidence = _GenesisRiskEvidence(
            checkpoint, "d" * 64, "e" * 64, 1, calendar, calendar.sha256,
            observed, mark, source, pin)

        def admit(ev):
            manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                        adapter=None, _shared_genesis_replay=replay,
                                        _shared_genesis_risk=ev)
            return manager.execute_entry(plan, account, recon=recon, now=NOW,
                                         reconciled=True)

        def rows():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture(), read())

        before = rows()
        if old_schema:
            # DDL can initialize a connection-local TEMP schema even when
            # no temporary objects exist. Corrupt the physical schema from
            # a separate writer so the owner reaches the checkpoint check,
            # not the earlier main-only topology fence.
            ddl = sqlite3.connect(self.path, isolation_level=None)
            try:
                ddl.execute(
                    "ALTER TABLE session_equity_rollovers DROP COLUMN opening_source_receipt")
            finally:
                ddl.close()

            def assert_refusal(book, ledger, venue):
                db = ledger._db
                self.assertIs(book._db, db)
                self.assertEqual([row[1] for row in db.execute(
                    "PRAGMA database_list")], ["main"])
                self.assertNotIn("opening_source_receipt", [
                    row[1] for row in db.execute(
                        "PRAGMA main.table_info(session_equity_rollovers)")])
                dump = tuple(db.iterdump())
                changes = db.total_changes
                manager = PaperOrderManager(
                    book=book, ledger=ledger, adapter=None,
                    _shared_genesis_replay=venue, _shared_genesis_risk=evidence)
                with patch.object(venue, "_execute_in_transaction") as execute:
                    with self.assertRaisesRegex(ValueError, "^SESSION_CHECKPOINT_CORRUPT$"):
                        manager.execute_entry(plan, account, recon=recon,
                                              now=NOW, reconciled=True)
                    execute.assert_not_called()
                self.assertFalse(db.in_transaction)
                self.assertEqual(tuple(db.iterdump()), dump)
                self.assertEqual(db.total_changes, changes)
                self.assertEqual((book._transaction_rows(), ledger._transaction_rows(),
                                  venue.checkpoint_digest_fixture()), before[:3])
                return dump

            dump = assert_refusal(self.book, self.ledger, replay)
            # Reconstruct the fixture owner and venue from durable storage;
            # no checkpoint bootstrap or schema migration is permitted.
            cold_book = OfflineReservations(self.path, session_id=SESSION)
            cold_ledger = OrderLedger(self.path, session_id=SESSION)
            self.addCleanup(cold_ledger.close)
            cold_book.close()
            cold_book._db = cold_ledger._db
            self.assertEqual(tuple(cold_ledger._db.iterdump()), dump)
            self.assertEqual(assert_refusal(cold_book, cold_ledger, reopened), dump)
            reader = sqlite3.connect(self.path)
            try:
                self.assertEqual(tuple(reader.iterdump()), dump)
                with self.assertRaisesRegex(ValueError, "^SESSION_CHECKPOINT_CORRUPT$"):
                    equity_epoch_snapshot(reader, **evidence.identity())
                self.assertFalse(reader.in_transaction)
            finally:
                reader.close()
            return
        if halt_before_admission:
            # Deliberately synthetic loss observation: not a loss derived
            # from the flat fixture's actual cash or authenticated marks.
            from alphora.session_equity_history import commit_session_loss_observation

            self.db.execute("PRAGMA main.synchronous=FULL")
            # A retained high-equity receipt is recovery evidence, not a
            # fresh observation for admission preparation.
            changes = self.db.total_changes
            with self.assertRaisesRegex(ValueError, "NEW_RECEIPT_REQUIRED"):
                commit_session_loss_observation(
                    self.db, checkpoint, equity=D("100000"), receipt=digest,
                    reconciled=True, marks_verified=True,
                    require_new_receipt=True, **evidence.identity())
            self.assertEqual(self.db.total_changes, changes)
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(rows(), before)
            loss_source = "7" * 64
            loss_receipt = canonical_mark_vector_receipt(
                session_id=SESSION, observed_at=observed, source_receipt=loss_source,
                marks={"SPY": mark})
            stopped = commit_session_loss_observation(
                self.db, checkpoint, equity=D("98000"), receipt=loss_receipt,
                reconciled=True, marks_verified=True,
                require_new_receipt=True, **evidence.identity())
            self.assertTrue(stopped.state.halted)
            self.assertFalse(self.db.in_transaction)
            halted_rows = rows()
            self.assertEqual(halted_rows[:3], before[:3])
            self.assertEqual(halted_rows[3], stopped)
            new_pin = canonical_paper_buy_cost_intent_receipt(
                expected=stopped, proposal=proposal, order_id=key,
                enrollment_digest=enrollment_digest, fee_per_order=replay._fee,
                slippage_bps=replay._slippage)
            stopped_evidence = replace(evidence, expected=stopped,
                                       source_receipt=loss_source,
                                       cost_intent_receipt=new_pin)
            with patch.object(replay, "_execute_in_transaction") as execute:
                for ev, error in ((evidence, "STALE_EQUITY_EPOCH_SNAPSHOT"),
                                  (stopped_evidence, "SESSION_RISK_HALT_MISMATCH")):
                    with self.subTest(error=error):
                        with self.assertRaisesRegex(ValueError, "^" + error + "$"):
                            admit(ev)
                        self.assertFalse(self.db.in_transaction)
                        self.assertEqual(rows(), halted_rows)
                execute.assert_not_called()
            self.assert_reopened_empty()
            with sqlite3.connect(self.path) as reader:
                self.assertEqual(equity_epoch_snapshot(reader, **evidence.identity()),
                                 stopped)
            return
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "GENESIS_RISK_EVIDENCE_REQUIRED"):
            admit(None)
        self.assertEqual(rows(), before)
        self.assertFalse(self.db.in_transaction)
        stale_pin = canonical_paper_buy_cost_intent_receipt(
            expected=before_mark, proposal=proposal, order_id=key,
            enrollment_digest=enrollment_digest, fee_per_order=replay._fee,
            slippage_bps=replay._slippage)
        alternate_pin = canonical_paper_buy_cost_intent_receipt(
            expected=checkpoint, proposal=proposal, order_id=key,
            enrollment_digest=alternate._risk_enrollment_digest(),
            fee_per_order=replay._fee, slippage_bps=replay._slippage)
        for invalid in (replace(evidence, cost_intent_receipt="2" * 64),
                        replace(evidence, cost_intent_receipt=alternate_pin),
                        replace(evidence, expected=before_mark, cost_intent_receipt=stale_pin),
                        replace(evidence, mark=D("51")),
                        replace(evidence, observed_at="2026-11-02T14:59:59Z")):
            with self.assertRaises((ValueError, FinancialTransactionError)):
                admit(invalid)
            self.assertEqual(rows(), before)
            self.assertFalse(self.db.in_transaction)
        def rename_book_metadata(source, target):
            # ALTER TABLE may initialize TEMP on its own connection even
            # without temporary objects. Inject durable catalog damage from
            # a separate writer; keep the tested financial owner main-only.
            ddl = sqlite3.connect(self.path, isolation_level=None)
            try:
                ddl.execute("BEGIN IMMEDIATE")
                ddl.execute(f'ALTER TABLE "{source}" RENAME TO meta_intermediate')
                ddl.execute(f'ALTER TABLE meta_intermediate RENAME TO "{target}"')
                ddl.commit()
            finally:
                ddl.close()
            self.assertEqual([row[1] for row in self.db.execute(
                "PRAGMA database_list")], ["main"])

        # A SQL-resolvable but noncanonical book marker must not permit
        # a fresh manager entry. Compare the actual stored rows even while
        # the high-level checkpoint observer is intentionally unavailable.
        rename_book_metadata("book_meta", "BOOK_META")
        try:
            corrupt_rows = tuple(self.db.iterdump())
            with self.assertRaisesRegex(ValueError, "BOOK_EQUITY_METADATA_SCHEMA_INVALID"):
                store.snapshot()
            with patch.object(replay, "_execute_in_transaction") as execute:
                with self.assertRaisesRegex(ValueError,
                                            "^BOOK_EQUITY_METADATA_SCHEMA_INVALID$"):
                    admit(evidence)
                execute.assert_not_called()
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(tuple(self.db.iterdump()), corrupt_rows)
        finally:
            rename_book_metadata("BOOK_META", "book_meta")
        self.assertEqual(rows(), before)
        with patch.object(replay, "_execute_in_transaction", side_effect=RuntimeError("venue fault")):
            with self.assertRaisesRegex(RuntimeError, "venue fault"):
                admit(evidence)
        self.assertEqual(rows(), before)
        from alphora.session_risk_binding import revalidate_locked_book_enrolled_buy_inputs

        def unexpected_write(*args, **kwargs):
            result = revalidate_locked_book_enrolled_buy_inputs(*args, **kwargs)
            self.db.execute("UPDATE book_meta SET value=value WHERE key='cash'")
            return result

        with patch("alphora.session_risk_binding.revalidate_locked_book_enrolled_buy_inputs",
                   side_effect=unexpected_write) as compare:
            with patch.object(replay, "_execute_in_transaction") as execute:
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "^FINANCIAL_READ_ONLY_WRITE$"):
                    admit(evidence)
                compare.assert_called_once()
                execute.assert_not_called()
        self.assertEqual(rows(), before)
        self.assertFalse(self.db.in_transaction)
        view = admit(evidence)
        self.assertEqual(view.status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))
        self.assertEqual(read(), checkpoint)
        committed = rows()
        self.assertEqual(replay._risk_enrollment_digest(), enrollment_digest)
        # The original risk pin is not persisted with the ACK. Neither an
        # identical request nor altered evidence can authorize an entry retry.
        def refuse_retry(ev, expected_rows):
            with patch.object(replay, "_execute_in_transaction") as execute:
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "GENESIS_ACK_INSPECTION_REQUIRED"):
                    admit(ev)
                execute.assert_not_called()
            self.assertEqual(rows(), expected_rows)
            self.assertFalse(self.db.in_transaction)

        for retry in (evidence, replace(evidence, cost_intent_receipt=alternate_pin),
                      replace(evidence, mark=D("51")),
                      replace(evidence, source_receipt="3" * 64),
                      replace(evidence, calendar_digest="4" * 64)):
            refuse_retry(retry, committed)
        from alphora._genesis_admission import _inspect_genesis_ack_fixture
        intent = replace(self.genesis_intent(replay), order_id=key)
        historical = _inspect_genesis_ack_fixture(
            self.db, self.book, self.ledger, replay, intent)
        self.assertEqual(historical.order_id, key)
        self.assertEqual(rows(), committed)
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "GENESIS_RISK_EVIDENCE_REQUIRED"):
            admit(None)
        self.assertEqual(rows(), committed)
        self.assertEqual([row[1] for row in self.db.execute(
            "PRAGMA database_list")], ["main"])

        # The admission pin is not a fresh fill authorization. Preserve
        # the acknowledged order and its hold until the owner supports the
        # checkpoint-bearing settlement lifecycle.
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay,
                                    _shared_genesis_risk=evidence)
        at = NOW + timedelta(seconds=1)
        def refuse_advance():
            with patch.object(replay, "_execute_in_transaction") as execute:
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "GENESIS_FILL_CHECKPOINT_UNSUPPORTED"):
                    manager.advance({"SPY": D("49")}, at=at)
                execute.assert_not_called()
            self.assertFalse(self.db.in_transaction)

        refuse_advance()
        self.assertEqual(rows(), committed)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt="8" * 64,
                     expected_revision=checkpoint.state.revision,
                     reconciled=True, marks_verified=True)
        repinned = read()
        self.assertFalse(repinned.state.halted)
        self.assertNotEqual(repinned, checkpoint)
        repinned_cost = canonical_paper_buy_cost_intent_receipt(
            expected=repinned, proposal=proposal, order_id=key,
            enrollment_digest=enrollment_digest, fee_per_order=replay._fee,
            slippage_bps=replay._slippage)
        after_repin = rows()
        self.assertEqual(after_repin[:3], committed[:3])
        refuse_retry(replace(evidence, expected=repinned,
                             cost_intent_receipt=repinned_cost), after_repin)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("98000"), receipt="9" * 64,
                     expected_revision=repinned.state.revision,
                     reconciled=True, marks_verified=True)
        halted = read()
        self.assertTrue(halted.state.halted)
        self.assertFalse(self.book.snapshot().halted)
        after_halt = rows()
        self.assertEqual(after_halt[:3], committed[:3])
        # Neither the old admission pin nor an updated halted snapshot
        # can be returned as a current ACK by the admission endpoint.
        for retry in (evidence, replace(evidence, expected=halted)):
            refuse_retry(retry, after_halt)
        historical = _inspect_genesis_ack_fixture(
            self.db, self.book, self.ledger, replay, intent)
        self.assertEqual(historical.order_id, key)
        self.assertEqual(rows(), after_halt)
        refuse_advance()
        self.assertEqual(rows(), after_halt)
        self.assertEqual(self.ledger.get(key).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        with sqlite3.connect(self.path) as reader:
            self.assertEqual(equity_epoch_snapshot(
                reader, authority_id="d" * 64, account_digest="e" * 64,
                generation=1), halted)

        # Cancel the exact acknowledged, zero-fill hold, not a new trade.
        # A stale admission revision is deliberately not a fresh risk grant.
        unpinned = PaperOrderManager(book=self.book, ledger=self.ledger,
                                     adapter=None, _shared_genesis_replay=replay)
        with self.assertRaises(FinancialTransactionError):
            unpinned.cancel(key, now=at)
        self.assertEqual(rows(), after_halt)
        # Topology is connection-local: exercise a separately reopened
        # owner so TEMP initialization does not contaminate the valid owner.
        shadow_book = OfflineReservations(self.path, session_id=SESSION)
        shadow_ledger = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(shadow_ledger.close)
        shadow_book.close()
        shadow_book._db = shadow_ledger._db
        shadow_db = shadow_ledger._db
        shadow_store = SessionEquityCheckpoint(shadow_db)
        shadow_manager = PaperOrderManager(
            book=shadow_book, ledger=shadow_ledger, adapter=None,
            _shared_genesis_replay=reopened, _shared_genesis_risk=evidence)
        shadow_db.execute("ATTACH DATABASE ':memory:' AS shadow")
        for topology in ("ATTACHED_DATABASE", "TEMP_SHADOW"):
            if topology == "TEMP_SHADOW":
                shadow_db.execute("DETACH DATABASE shadow")
                shadow_db.execute(
                    "CREATE TEMP TABLE session_equity_checkpoint AS "
                    "SELECT * FROM main.session_equity_checkpoint")
                shadow_db.execute(
                    "UPDATE temp.session_equity_checkpoint SET halted=0")
                self.assertEqual(shadow_db.execute(
                    "SELECT halted FROM session_equity_checkpoint").fetchone(), (0,))
            with self.assertRaisesRegex(ValueError, "EQUITY_HISTORY_SCHEMA:" + topology):
                shadow_store.snapshot()
            with patch.object(reopened, "_execute_in_transaction") as execute:
                with self.assertRaises((ValueError, FinancialTransactionError)):
                    shadow_manager.cancel(key, now=at)
                execute.assert_not_called()
            self.assertFalse(shadow_db.in_transaction)
            self.assertEqual(rows(), after_halt)
        shadow_db.execute("DROP TABLE temp.session_equity_checkpoint")
        self.assertTrue(shadow_store.snapshot().halted)
        self.assertEqual(rows(), after_halt)
        # Exercise the actual halted-order cancellation and fill routes
        # against the same noncanonical durable metadata marker.
        rename_book_metadata("book_meta", "BOOK_META")
        try:
            corrupt_rows = tuple(self.db.iterdump())
            with patch.object(replay, "_execute_in_transaction") as execute:
                for operation, error_type, error in (
                        (lambda: manager.cancel(key, now=at), ValueError,
                         "BOOK_EQUITY_METADATA_SCHEMA_INVALID"),
                        (lambda: manager.advance({"SPY": D("49")}, at=at),
                         FinancialTransactionError, "GENESIS_FILL_CHECKPOINT_UNSUPPORTED")):
                    # Advance is independently forbidden for all enrolled
                    # stores; it is not a test of the metadata validator.
                    with self.assertRaisesRegex(error_type, "^" + error + "$"):
                        operation()
                    self.assertFalse(self.db.in_transaction)
                    self.assertEqual(tuple(self.db.iterdump()), corrupt_rows)
                execute.assert_not_called()
        finally:
            rename_book_metadata("BOOK_META", "book_meta")
        self.assertEqual(rows(), after_halt)
        original_execute = replay._execute_in_transaction

        def changed_checkpoint(*args, **kwargs):
            receipt = original_execute(*args, **kwargs)
            store.observe(session_id=SESSION, equity=D("98000"), receipt="7" * 64,
                          expected_revision=halted.state.revision,
                          reconciled=True, marks_verified=True)
            return receipt

        with patch.object(replay, "_execute_in_transaction",
                          side_effect=changed_checkpoint):
            with self.assertRaisesRegex(FinancialTransactionError,
                                        "FINANCIAL_COMPONENT_WRITE_MISMATCH:equity"):
                manager.cancel(key, now=at)
        self.assertEqual(rows(), after_halt)
        self.assertFalse(self.db.in_transaction)
        self.book.halt()
        token = self.book.begin_reconciliation()
        # A loss halt alone does not prevent reconciliation from starting.
        self.assertIsNotNone(token)
        checking = rows()
        with self.assertRaises(FinancialTransactionError):
            manager.cancel(key, now=at)
        self.assertEqual(rows(), checking)
        self.book.finish_reconciliation(token, fatal=False)
        cancelled = manager.cancel(key, now=at)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(cancelled.filled, 0)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(read(), halted)
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash, D(0))
        terminal = rows()
        # Recover a lost cancellation response on independently reopened
        # handles, without ever calling the venue mutation again.
        reopened_book = OfflineReservations(self.path, session_id=SESSION)
        reopened_ledger = OrderLedger(self.path, session_id=SESSION)
        self.addCleanup(reopened_ledger.close)
        reopened_book.close()
        reopened_book._db = reopened_ledger._db
        reopened_manager = PaperOrderManager(
            book=reopened_book, ledger=reopened_ledger, adapter=None,
            _shared_genesis_replay=reopened, _shared_genesis_risk=evidence)
        with patch.object(reopened, "_execute_in_transaction") as execute:
            self.assertEqual(reopened_manager.cancel(key, now=at), cancelled)
            with self.assertRaises(FinancialTransactionError):
                reopened_manager.cancel("0" * 64, now=at)
            # Synthetic authority identity is caller-asserted, not authenticated;
            # invalid generation is rejected, but a different valid authority
            # string alone is not proof of a different enrolled account.
            wrong = PaperOrderManager(
                book=reopened_book, ledger=reopened_ledger, adapter=None,
                _shared_genesis_replay=reopened,
                _shared_genesis_risk=replace(evidence, generation=0))
            with self.assertRaises((ValueError, FinancialTransactionError)):
                wrong.cancel(key, now=at)
            execute.assert_not_called()
        self.assertFalse(reopened_ledger._db.in_transaction)
        self.assertEqual(rows(), terminal)
        result = _inspect_genesis_cancel_fixture(self.db, self.book, self.ledger,
                                                  replay, intent)
        self.assertEqual(result.order_id, key)
        self.assertTrue(result.book_halted_at_inspection)
        self.assertEqual(rows(), terminal)
        token = self.book.begin_reconciliation()
        self.assertIsNotNone(token)
        for guard in ("CHECKING", "FATAL"):
            if guard == "FATAL":
                self.assertTrue(self.book.finish_reconciliation(None, fatal=True))
            guarded = rows()
            with patch.object(reopened, "_execute_in_transaction") as execute:
                with self.assertRaises(FinancialTransactionError):
                    reopened_manager.cancel(key, now=at)
                execute.assert_not_called()
            self.assertEqual(rows(), guarded)
            self.assertFalse(reopened_ledger._db.in_transaction)
        self.assertFalse(self.db.in_transaction)

    def test_checkpoint_halt_cannot_be_bypassed_by_unpinned_genesis(self):
        replay = self.bind_replay_fixture()
        store, read = self.bind_checkpoint_fixture()
        intent = self.genesis_intent(replay)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("98000"), receipt="f" * 64,
                     expected_revision=0, reconciled=True, marks_verified=True)
        halted = read()
        self.assertTrue(halted.state.halted)
        self.assertFalse(self.book.snapshot().halted)
        before = (self.book._transaction_rows(), self.ledger._transaction_rows(),
                  replay.checkpoint_digest_fixture())
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "GENESIS_RISK_EVIDENCE_REQUIRED"):
            _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                       replay, intent, now=NOW)
        self.assertEqual((self.book._transaction_rows(), self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)
        self.assertFalse(self.db.in_transaction)
        self.assert_reopened_empty()
        with sqlite3.connect(self.path) as reader:
            self.assertEqual(equity_epoch_snapshot(
                reader, authority_id="d" * 64, account_digest="e" * 64,
                generation=1), halted)
        # A surviving witness alone must not be mistaken for legacy genesis.
        self.db.execute("BEGIN IMMEDIATE")
        for name, in self.db.execute(
                "SELECT name FROM main.sqlite_master WHERE type='table' "
                "AND name GLOB 'session_equity_*'").fetchall():
            self.db.execute(f'DROP TABLE "{name}"')
        self.db.commit()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "GENESIS_RISK_EVIDENCE_REQUIRED"):
            _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                       replay, intent, now=NOW)
        self.assertEqual((self.book._transaction_rows(), self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)
        self.assertFalse(self.db.in_transaction)

    def test_shared_manager_full_buy_advance_routes_to_owner(self):
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())
        at = NOW + timedelta(seconds=1)
        before = evidence()
        with self.assertRaises(FinancialTransactionError):
            manager.advance({"SPY": D("49")}, at=at)
        self.assertEqual(evidence(), before)
        PaperOrderManager._admit_shared_genesis_fixture(
            book=self.book, ledger=self.ledger, replay=replay, intent=intent, now=NOW)
        acknowledged = evidence()
        # A partial checkpoint schema or surviving enrollment witness is
        # not a checkpoint-free fixture, even with no checkpoint tables.
        for marker in ("session_equity_marks", "book_equity_enrollment",
                       "session_equity_unknown_fixture"):
            with self.subTest(marker=marker):
                self.db.execute(f"CREATE TABLE {marker}(dummy INTEGER)")
                try:
                    with self.assertRaisesRegex(FinancialTransactionError,
                                                "GENESIS_FILL_CHECKPOINT_UNSUPPORTED"):
                        manager.advance({"SPY": D("49")}, at=at)
                    self.assertEqual(evidence(), acknowledged)
                    self.assertFalse(self.db.in_transaction)
                finally:
                    self.db.execute(f"DROP TABLE {marker}")
        for marks in ({}, {"QQQ": D("49")}, {"SPY": D("49"), "QQQ": D("49")},
                      {"SPY": D("51")}, {"SPY": D("48")}, {"SPY": D("NaN")}):
            with self.assertRaises(FinancialTransactionError):
                manager.advance(marks, at=at)
            self.assertEqual(evidence(), acknowledged)
        with patch.object(self.book, "_record_checked_buy_fill_locked",
                          side_effect=RuntimeError("injected settlement failure")):
            with self.assertRaises((RuntimeError, FinancialTransactionError)):
                manager.advance({"SPY": D("49")}, at=at)
        self.assertEqual(evidence(), acknowledged)
        fills = manager.advance({"SPY": D("49")}, at=at)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].client_order_id, OID)
        self.assertEqual(self.ledger.get(OID).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        committed = evidence()
        self.assertEqual(manager.advance({"SPY": D("49")}, at=at), fills)
        with self.assertRaises(FinancialTransactionError):
            manager.advance({"SPY": D("49.01")}, at=at)
        self.assertEqual(evidence(), committed)
        self.assertFalse(self.db.in_transaction)

    def test_shared_manager_fill_serializes_competing_enrollment_writer(self):
        # Actual manager path: a competing writer cannot enroll after
        # the last checkpoint check but before local venue mutation.
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                   replay, intent, now=NOW)
        writer = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA busy_timeout=0")
        original = replay._execute_in_transaction

        def contend(*args, **kwargs):
            self.assertTrue(self.db.in_transaction)
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                writer.execute("CREATE TABLE session_equity_unknown_fixture(dummy INTEGER)")
            self.assertFalse(writer.in_transaction)
            self.assertEqual(writer.execute(
                "SELECT status FROM orders WHERE client_order_id=?", (OID,)
            ).fetchone(), ("ACKED",))
            self.assertEqual(writer.execute(
                "SELECT COUNT(*) FROM order_fills").fetchone(), (0,))
            return original(*args, **kwargs)

        at = NOW + timedelta(seconds=1)
        with patch.object(replay, "_execute_in_transaction",
                          side_effect=contend) as execute:
            fills = manager.advance({"SPY": D("49")}, at=at)
            execute.assert_called_once()
        self.assertEqual(len(fills), 1)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(writer.execute(
            "SELECT status FROM orders WHERE client_order_id=?", (OID,)
        ).fetchone(), ("FILLED",))
        self.assertEqual(writer.execute(
            "SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
        self.assertEqual(self.book.snapshot().cash, D("95100"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        # Once settlement commits the same competing DDL can obtain the
        # writer slot. This is serialization, not permanent schema immunity.
        writer.execute("CREATE TABLE session_equity_unknown_fixture(dummy INTEGER)")

    def test_shared_manager_atomic_unfilled_cancellation_fixture(self):
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        with self.assertRaises(FinancialTransactionError):
            manager.cancel(OID, now=NOW)
        self.assertEqual(evidence(), before)
        PaperOrderManager._admit_shared_genesis_fixture(
            book=self.book, ledger=self.ledger, replay=replay, intent=intent, now=NOW)
        committed = evidence()
        at = NOW + timedelta(seconds=1)
        for ddl in (
                "BEFORE INSERT ON events BEGIN SELECT RAISE(IGNORE); END",
                "BEFORE UPDATE ON orders WHEN NEW.status='CANCELLED' "
                "BEGIN SELECT RAISE(IGNORE); END",
                "BEFORE UPDATE ON buy_intents BEGIN SELECT RAISE(IGNORE); END"):
            with self.subTest(ddl=ddl):
                self.db.execute("CREATE TRIGGER cancel_fault " + ddl)
                try:
                    with self.assertRaises((FinancialTransactionError, ValueError,
                                            LedgerIntegrityError)):
                        manager.cancel(OID, now=at)
                    self.assertEqual(evidence(), committed)
                    self.assertFalse(self.db.in_transaction)
                finally:
                    self.db.execute("DROP TRIGGER cancel_fault")
        cancelled = manager.cancel(OID, now=at)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(cancelled.filled, 0)
        self.assertEqual(self.book.snapshot().cash, D("100000"))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        venue = replay.inspect_fixture()
        self.assertEqual(venue.account_snapshot().reserved_cash, D(0))
        self.assertEqual(venue.account_snapshot().cash, D("100000"))
        self.assertEqual(venue.open_orders(), ())
        terminal = evidence()
        self.assertEqual(manager.cancel(OID, now=at), cancelled)
        self.assertEqual(evidence(), terminal)
        with self.assertRaises(FinancialTransactionError):
            PaperOrderManager._admit_shared_genesis_fixture(
                book=self.book, ledger=self.ledger, replay=replay, intent=intent, now=at)
        self.assertEqual(evidence(), terminal)

    def test_historical_cancel_inspection_preserves_halt_and_quarantine(self):
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        manager = PaperOrderManager(book=self.book, ledger=self.ledger,
                                    adapter=None, _shared_genesis_replay=replay)
        at = NOW + timedelta(seconds=1)

        def inspect(value=intent):
            return _inspect_genesis_cancel_fixture(
                self.db, self.book, self.ledger, replay, value)

        def evidence():
            return (self.book._raw_transaction_rows(),
                    self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        with self.assertRaises(FinancialTransactionError):
            inspect()
        self.assertEqual(evidence(), before)
        _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                   replay, intent, now=NOW)
        before = evidence()
        with self.assertRaises(FinancialTransactionError):
            inspect()
        self.assertEqual(evidence(), before)
        cancelled = manager.cancel(OID, now=at)
        result = inspect()
        self.assertEqual(result.order_id, OID)
        self.assertEqual(result.broker_order_id, cancelled.broker_order_id)
        self.assertEqual(result.guard_at_inspection, "CLEAR")
        self.assertFalse(result.book_halted_at_inspection)
        self.book.halt()
        writer = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(writer.close)
        for guard in ("CLEAR", "CHECKING", "FATAL"):
            with self.subTest(guard=guard):
                if guard == "CHECKING":
                    self.assertIsNotNone(writer.begin_reconciliation())
                elif guard == "FATAL":
                    self.assertTrue(writer.finish_reconciliation(None, fatal=True))
                before = evidence()
                result = inspect()
                self.assertEqual(result.order_id, OID)
                self.assertEqual(result.broker_order_id, cancelled.broker_order_id)
                self.assertEqual(result.guard_at_inspection, guard)
                self.assertTrue(result.book_halted_at_inspection)
                self.assertFalse(hasattr(result, "accepted"))
                with self.assertRaises(FinancialTransactionError):
                    inspect(replace(intent, qty=99))
                with self.assertRaises(FinancialTransactionError):
                    _inspect_genesis_ack_fixture(
                        self.db, self.book, self.ledger, replay, intent)
                with self.assertRaises(FinancialTransactionError):
                    manager.cancel(OID, now=at)
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(evidence(), before)
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(self.book.snapshot().cash, D("100000"))

    def test_genesis_owner_rejects_nonzero_enrolled_slippage(self):
        replay = self.bind_replay_fixture(slippage_bps="1")
        intent = self.genesis_intent(replay)
        before = (self.book._transaction_rows(), self.ledger._transaction_rows(),
                  replay.checkpoint_digest_fixture())
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "GENESIS_ADMISSION_MISMATCH"):
            _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                       replay, intent, now=NOW)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual((self.book._transaction_rows(), self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)
        self.assert_reopened_empty()

    def test_genesis_owner_rejects_attached_database(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        before = (self.book._transaction_rows(), self.ledger._transaction_rows(),
                  replay.checkpoint_digest_fixture())
        self.db.execute("ATTACH DATABASE ':memory:' AS unrelated")
        try:
            with self.assertRaisesRegex(FinancialTransactionError,
                                        "GENESIS_ADMISSION_MISMATCH"):
                _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                           replay, intent, now=NOW)
            self.assertFalse(self.db.in_transaction)
        finally:
            self.db.execute("DETACH DATABASE unrelated")
        self.assertEqual((self.book._transaction_rows(), self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)
        self.assert_reopened_empty()
        self.assertTrue(_admit_genesis_buy_fixture(
            self.db, self.book, self.ledger, replay, intent, now=NOW)["accepted"])

    def test_genesis_owner_full_retry_and_conflicting_intent(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)

        def admit(value):
            return _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                               replay, value, now=NOW)

        receipt = admit(intent)
        before = (self.book.snapshot(), self.ledger.get(OID),
                  replay.checkpoint_digest_fixture())
        self.assertEqual(admit(intent), receipt)
        for different in (replace(intent, qty=99), replace(intent, price=D("49")),
                          replace(intent, stop=D("47")),
                          replace(intent, policy_digest="0" * 64)):
            with self.assertRaises(FinancialTransactionError):
                admit(different)
        self.assertEqual((self.book.snapshot(), self.ledger.get(OID),
                          replay.checkpoint_digest_fixture()), before)
        self.assertEqual(before[0].reserved_cash, D("5000"))

    def test_semantic_invariant_rejects_individually_valid_component_writes(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        account = PaperAccount(D("100000"), D("100000"), D("100000"), D(0), SESSION)
        before = replay.checkpoint_digest_fixture()
        # All component mutations are structurally valid. An owner-level
        # semantic mismatch must abort the entire transaction nonetheless.
        for book_qty, ledger_qty, venue_qty, fee in (
                (99, 100, 100, D(0)), (100, 99, 100, D(0)),
                (100, 100, 99, D(0)), (100, 100, 100, D("1"))):
            with self.subTest(book=book_qty, ledger=ledger_qty, venue=venue_qty, fee=fee):
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "GENESIS_ADMISSION_MISMATCH"):
                    with _financial_write(self.db, self.snapshots) as tx:
                        tx.apply("book", self.book._reserve_genesis_buy_locked,
                                 OID, account, BuyProposal("SPY", D(book_qty),
                                 D("50"), D("48")), fee_budget=fee, reconciled=True)
                        tx.apply("ledger", self.ledger._create_locked, OID,
                                 symbol="SPY", side="BUY", qty=ledger_qty,
                                 limit_price=D("50"), stop_price=D("48"), now=NOW)
                        tx.apply("ledger", self.ledger._mark_sent_locked, OID,
                                 now=NOW, require_dispatch_slot=True)
                        receipt = tx.apply("venue", replay._execute_in_transaction,
                                           self.db, OID,
                                           replace(intent, qty=venue_qty).command(),
                                           transition=False)
                        self.assertTrue(receipt["accepted"])
                        tx.apply("ledger", self.ledger._mark_acked_locked, OID,
                                 receipt["broker_order_id"], now=NOW)
                        _verify_genesis_buy(self.db, self.book, self.ledger, replay, intent)
                self.assert_reopened_empty()
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(replay.checkpoint_digest_fixture(), before)
        self.assertTrue(_admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                                   replay, intent, now=NOW)["accepted"])

    def test_historical_ack_inspection_does_not_admit_or_clear_guard(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)

        def inspect(value=intent):
            return _inspect_genesis_ack_fixture(self.db, self.book, self.ledger,
                                                replay, value)

        def admit(value=intent):
            return _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                               replay, value, now=NOW)

        def evidence():
            return (self.book._raw_transaction_rows(),
                    self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture())

        before = evidence()
        with self.assertRaises(FinancialTransactionError):
            inspect()
        self.assertEqual(evidence(), before)
        receipt = admit()
        result = inspect()
        self.assertEqual(result.broker_order_id, receipt["broker_order_id"])
        self.assertFalse(result.book_halted_at_inspection)
        self.assertEqual(result.guard_at_inspection, "CLEAR")
        for guard in ("CHECKING", "FATAL"):
            with self.subTest(guard=guard):
                with _financial_write(self.db, self.snapshots) as tx:
                    tx.apply("book", self.book._persist_guard, guard,
                             TOKEN if guard == "CHECKING" else None)
                before = evidence()
                result = inspect()
                self.assertEqual(result.order_id, OID)
                self.assertEqual(result.broker_order_id, receipt["broker_order_id"])
                self.assertEqual(result.guard_at_inspection, guard)
                self.assertTrue(result.book_halted_at_inspection)
                with self.assertRaises(FinancialTransactionError):
                    admit()
                with self.assertRaises(FinancialTransactionError):
                    inspect(replace(intent, qty=99))
                with self.assertRaises(FinancialTransactionError):
                    inspect(replace(intent, order_id="c" * 64))
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(evidence(), before)
                if guard == "CHECKING":
                    self.assertFalse(self.book.finish_reconciliation(TOKEN, fatal=False))
                    self.book.halt()
                    before = evidence()
                    self.assertTrue(inspect().book_halted_at_inspection)
                    self.assertEqual(inspect().guard_at_inspection, "CLEAR")
                    with self.assertRaises(FinancialTransactionError):
                        admit()
                    self.assertEqual(evidence(), before)

    def test_historical_ack_snapshot_cannot_authorize_retry_after_guard_commit(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)

        def admit():
            return _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                               replay, intent, now=NOW)

        receipt = admit()
        prior = (self.ledger.get(OID), replay.checkpoint_digest_fixture())
        writer = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(writer.close)

        def verify_then_quarantine(*args, **kwargs):
            result = _verify_genesis_buy(*args, **kwargs)
            # Verification has established the reader's WAL snapshot. Commit
            # FATAL on an independent connection before inspection returns.
            self.assertTrue(writer.finish_reconciliation(None, fatal=True))
            return result

        with patch("alphora._genesis_admission._verify_genesis_buy",
                   side_effect=verify_then_quarantine):
            evidence = _inspect_genesis_ack_fixture(
                self.db, self.book, self.ledger, replay, intent)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(evidence.broker_order_id, receipt["broker_order_id"])
        self.assertEqual(evidence.guard_at_inspection, "CLEAR")
        self.assertFalse(evidence.book_halted_at_inspection)
        self.assertFalse(hasattr(evidence, "admission_blocked"))
        self.assertEqual(self.book._guard_state(), ("FATAL", None))
        before = self.book._raw_transaction_rows()
        with self.assertRaises(FinancialTransactionError):
            admit()
        self.assertEqual(self.book._raw_transaction_rows(), before)
        self.assertEqual((self.ledger.get(OID), replay.checkpoint_digest_fixture()),
                         prior)
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))

    def test_genesis_owner_guard_first_denies_new_admission(self):
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        writer = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(writer.close)
        token = writer.begin_reconciliation()
        self.assertIsNotNone(token)
        for guard in ("CHECKING", "FATAL"):
            with self.subTest(guard=guard):
                if guard == "FATAL":
                    self.assertTrue(writer.finish_reconciliation(None, fatal=True))
                self.assertEqual(self.book._guard_state()[0], guard)
                before = (self.book._raw_transaction_rows(),
                          self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture())
                with self.assertRaises((ValueError, FinancialTransactionError)):
                    _admit_genesis_buy_fixture(self.db, self.book, self.ledger,
                                               replay, intent, now=NOW)
                self.assertEqual((self.book._raw_transaction_rows(),
                                  self.ledger._transaction_rows(),
                                  replay.checkpoint_digest_fixture()), before)
                self.assertIsNone(self.ledger.get(OID))
                self.assertEqual(self.book.snapshot().reserved_cash, D(0))
                self.assertEqual(replay.inspect_fixture().open_orders(), ())

    def test_genesis_owner_serializes_competing_quarantine_writer(self):
        # Test the actual owner lock, not an extra pre-dispatch guard read.
        # A second connection cannot persist quarantine while provisional
        # venue acceptance is inside BEGIN IMMEDIATE. No sleeps or timing
        # assumptions: the second writer requests a zero-timeout lock.
        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        writer = OfflineReservations(self.path, session_id=SESSION)
        self.addCleanup(writer.close)
        writer._db.execute("PRAGMA busy_timeout=0")

        def admit():
            return _admit_genesis_buy_fixture(
                self.db, self.book, self.ledger, replay, intent, now=NOW)

        def verify_under_contention(*args, **kwargs):
            result = _verify_genesis_buy(*args, **kwargs)
            self.assertTrue(self.db.in_transaction)
            self.assertTrue(result["accepted"])
            # Both guard paths must contend with the same write lock.
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                writer.begin_reconciliation()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                writer.finish_reconciliation(None, fatal=True)
            self.assertFalse(writer._db.in_transaction)
            # The independent reader must see no provisional order or hold.
            # Public snapshot() itself acquires a write lock to quarantine
            # corrupt data, so use an explicitly read-only SQL observation.
            writer._db.execute("BEGIN")
            try:
                self.assertEqual(writer._db.execute(
                    "SELECT COUNT(*) FROM buy_intents").fetchone(), (0,))
                self.assertEqual(writer._guard_state(), ("CLEAR", None))
                self.assertEqual(writer._db.execute(
                    "SELECT COUNT(*) FROM orders").fetchone(), (0,))
            finally:
                writer._db.execute("ROLLBACK")
            return result

        with patch("alphora._genesis_admission._verify_genesis_buy",
                   side_effect=verify_under_contention):
            receipt = admit()

        self.assertTrue(receipt["accepted"])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(writer.snapshot().reserved_cash, D("5000"))
        self.assertEqual(self.ledger.get(OID).status, "ACKED")
        self.assertTrue(writer.finish_reconciliation(None, fatal=True))
        self.assertEqual(self.book._guard_state(), ("FATAL", None))
        before = (self.book._raw_transaction_rows(),
                  self.ledger._transaction_rows(),
                  replay.checkpoint_digest_fixture())
        with self.assertRaises(FinancialTransactionError):
            admit()
        self.assertEqual((self.book._raw_transaction_rows(),
                          self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)
        self.assertFalse(self.db.in_transaction)

    def test_genesis_owner_abrupt_process_exit_at_commit_boundary(self):
        # A fresh interpreter opens the actual persisted stores. Exit after
        # semantic verification but before COMMIT, then after a complete
        # successful admission. No inherited SQLite connection or cleanup.
        import subprocess
        import sys

        replay = self.bind_replay_fixture()
        intent = self.genesis_intent(replay)
        initial = replay.checkpoint_digest_fixture()
        worker = r"""
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import patch
from alphora._genesis_admission import (
    _GenesisBuyIntent, _admit_genesis_buy_fixture, _verify_genesis_buy)
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations

path, phase = sys.argv[1:]
session = "2026-11-02"
book = OfflineReservations(path, session_id=session)
ledger = OrderLedger(path, session_id=session)
book.close()
book._db = ledger._db
venue = BoundedLocalReplay(path, account="shared-fixture",
                           generation="genesis", max_events=8)
intent = _GenesisBuyIntent("a" * 64, session, book._policy.fingerprint(),
                          venue._enrollment, "SPY", 100, D("50"), D("48"))
now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)

def die_after_verification(*args, **kwargs):
    result = _verify_genesis_buy(*args, **kwargs)
    if result.get("accepted") is not True or not ledger._db.in_transaction:
        raise AssertionError("expected provisional acceptance")
    os._exit(71)

if phase == "before":
    with patch("alphora._genesis_admission._verify_genesis_buy",
               side_effect=die_after_verification):
        _admit_genesis_buy_fixture(ledger._db, book, ledger, venue, intent, now=now)
    raise AssertionError("expected abrupt exit")
receipt = _admit_genesis_buy_fixture(
    ledger._db, book, ledger, venue, intent, now=now)
if receipt.get("accepted") is not True or ledger._db.in_transaction:
    raise AssertionError("expected committed acceptance")
os._exit(72)
"""
        def run(phase, code):
            result = subprocess.run(
                [sys.executable, "-c", worker, str(self.path), phase],
                capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, code,
                             result.stdout + result.stderr)

        run("before", 71)
        self.assert_reopened_empty()
        self.assertIsNone(self.ledger.get(OID))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(replay.checkpoint_digest_fixture(), initial)
        run("after", 72)
        self.assertEqual(self.ledger.get(OID).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D("5000"))
        self.assertEqual(replay.inspect_fixture().account_snapshot().reserved_cash,
                         D("5000"))
        before = (self.book._raw_transaction_rows(),
                  self.ledger._transaction_rows(),
                  replay.checkpoint_digest_fixture())
        receipt = _admit_genesis_buy_fixture(
            self.db, self.book, self.ledger, replay, intent, now=NOW)
        self.assertTrue(receipt["accepted"])
        self.assertEqual(receipt["broker_order_id"],
                         self.ledger.get(OID).broker_order_id)
        self.assertEqual((self.book._raw_transaction_rows(),
                          self.ledger._transaction_rows(),
                          replay.checkpoint_digest_fixture()), before)

    def test_shared_manager_flat_opening_is_read_only_and_never_activates(self):
        from datetime import timedelta
        from alphora.broker.manager import PaperOrderManager
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_rollover_flat import (
            FlatBoundaryView, preflight_flat_opening,
            recheck_flat_opening_in_owner_transaction)

        replay = self.bind_replay_fixture()
        store, read = self.bind_checkpoint_fixture()
        initial = read()
        identity = dict(authority_id="d" * 64, account_digest="e" * 64, generation=1)
        mark = "f" * 64
        first_open = NOW.replace(hour=14, minute=30)
        first_close = NOW.replace(hour=21, minute=0)
        next_open = first_open + timedelta(days=1)
        published = first_open - timedelta(days=1)
        days = (
            VenueDay(first_open.date(), "REGULAR", first_open, first_close, published),
            VenueDay(next_open.date(), "REGULAR", next_open,
                     first_close + timedelta(days=1), published),
        )
        calendar = inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[1].day,
            source="synthetic", revision="1", license_claim="synthetic", as_of=published)
        book = self.book.snapshot()
        venue = replay.inspect_fixture().account_snapshot()
        close = FlatBoundaryView(first_close, book, venue, (), (), (), mark)
        opening = FlatBoundaryView(next_open, book, venue, (), (), (), "a" * 64)
        pins = dict(calendar=calendar, expected_calendar_sha256=calendar.sha256,
                    expected_venue_mic="XNYS", next_session=next_open.date().isoformat(),
                    expected_final_mark_receipt=mark, expected_opening_receipt="a" * 64,
                    expected_policy_receipt=initial.state.policy_receipt)
        # Predict the final checkpoint to retain a derived candidate digest
        # as a non-final mark; the final mark then reaches that exact state.
        target = replace(initial.state, last_equity=D("100000"),
                         last_mark_receipt=mark, revision=2, observations=2)
        collision_source = "9" * 64
        collision_view = replace(opening, source_receipt=collision_source)
        collision_pins = dict(pins, expected_opening_receipt=collision_source)
        collision = preflight_flat_opening(target, close, collision_view, **collision_pins)
        with _financial_write(self.db, self.snapshots) as tx:
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt=collision.receipt, expected_revision=0,
                     reconciled=True, marks_verified=True)
            tx.apply("equity", store.observe, session_id=SESSION,
                     equity=D("100000"), receipt=mark, expected_revision=1,
                     reconciled=True, marks_verified=True)
        epoch = read()
        self.assertEqual(epoch.state, target)
        candidate = preflight_flat_opening(epoch.state, close, opening, **pins)
        manager = PaperOrderManager(book=self.book, ledger=self.ledger, adapter=None,
                                    _shared_genesis_replay=replay)

        def recheck(expected=epoch):
            return manager._recheck_shared_flat_opening_fixture(
                close, opening, expected_epoch=expected,
                expected_candidate=candidate, **pins, **identity)

        def evidence():
            return (self.book._transaction_rows(), self.ledger._transaction_rows(),
                    replay.checkpoint_digest_fixture(), read())

        before = evidence()
        before_dump = tuple(self.db.iterdump())
        before_changes = self.db.total_changes
        for source in ("c" * 64, collision.receipt, collision_source):
            with self.subTest(retained_opening=source):
                view = replace(opening, source_receipt=source)
                view_pins = dict(pins, expected_opening_receipt=source)
                proposal = preflight_flat_opening(epoch.state, close, view, **view_pins)
                with self.assertRaisesRegex(
                        ValueError, "FLAT_ROLLOVER_RETAINED_OPENING_RECEIPT"):
                    manager._recheck_shared_flat_opening_fixture(
                        close, view, expected_epoch=epoch,
                        expected_candidate=proposal, **view_pins, **identity)
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(evidence(), before)
                self.assertEqual(tuple(self.db.iterdump()), before_dump)
                self.assertEqual(self.db.total_changes, before_changes)
        contender = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        self.addCleanup(contender.close)

        def locked(*args, **kwargs):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                contender.execute("BEGIN IMMEDIATE")
            return recheck_flat_opening_in_owner_transaction(*args, **kwargs)

        with patch("alphora.session_rollover_flat.recheck_flat_opening_in_owner_transaction",
                   side_effect=locked) as check:
            self.assertEqual(recheck(), candidate)
        check.assert_called_once()
        self.assertEqual(candidate.opening_equity, D("100000"))
        self.assertEqual(candidate.opening_source_receipt, opening.source_receipt)
        # Preserve the raw identity independently of the derived digest. A
        # caller cannot substitute just the raw source on a pinned candidate.
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_CANDIDATE_MISMATCH"):
            manager._recheck_shared_flat_opening_fixture(
                close, opening, expected_epoch=epoch,
                expected_candidate=replace(candidate, opening_source_receipt="8" * 64),
                **pins, **identity)
        self.assertEqual(evidence(), before)
        self.assertEqual(tuple(self.db.iterdump()), before_dump)
        self.assertEqual(self.db.total_changes, before_changes)
        self.assertFalse(self.db.in_transaction)
        contender.execute("BEGIN IMMEDIATE")
        contender.execute("ROLLBACK")
        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
            recheck(initial)
        self.assertEqual(evidence(), before)
        self.db.execute("BEGIN")
        try:
            with self.assertRaisesRegex(FinancialTransactionError, "NESTED"):
                recheck()
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.execute("ROLLBACK")

        def unexpected_write(*args, **kwargs):
            self.db.execute("UPDATE book_meta SET value=value WHERE key='cash'")
            return recheck_flat_opening_in_owner_transaction(*args, **kwargs)

        with patch("alphora.session_rollover_flat.recheck_flat_opening_in_owner_transaction",
                   side_effect=unexpected_write):
            with self.assertRaisesRegex(FinancialTransactionError, "FINANCIAL_READ_ONLY_WRITE"):
                recheck()
        self.assertEqual(evidence(), before)
        # A live local venue event with no corresponding accounting history
        # cannot be substituted for the never-used flat replay evidence.
        with _financial_write(self.db, self.snapshots) as tx:
            self.dispatch_fixture(tx, replay)
        after_dispatch = evidence()
        with self.assertRaisesRegex(FinancialTransactionError, "VENUE_HISTORY_UNSUPPORTED"):
            recheck()
        self.assertEqual(evidence(), after_dispatch)
        with _financial_write(self.db, self.snapshots) as tx:
            self.guard(tx)
        guarded = evidence()
        with self.assertRaisesRegex(ValueError, "FLAT_ROLLOVER_UNSAFE_STATE"):
            recheck()
        self.assertEqual(evidence(), guarded)
        self.assertEqual(store.snapshot(), epoch.state)
        self.assertEqual(self.book._meta("starting_cash"), "100000")
        self.assertFalse(self.db.in_transaction)
