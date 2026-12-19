"""Recover #127 actual-component transaction evidence on the scoped owner.

Synthetic local fixture only: CREATED plus venue acceptance is not an ACK,
manager authorization, authenticated non-dispatch evidence or settlement.
"""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest

from alphora._financial_transaction import FinancialTransactionError
from alphora._genesis_admission import (
    _GenesisBuyIntent, _verify_genesis_pair, _read_genesis_refusal_fixture,
)
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class ScopedReplayOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "shared.db"
        self.session = "2026-12-06"
        self.now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        self.ledger.close()
        self.db = self.book._db
        self.ledger._db = self.db
        self.intent = _GenesisBuyIntent("a" * 64, self.session,
            self.book._policy.fingerprint(), "SPY", 100, D(50), D(48), D(1))
        self.replay = self.venue()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.replay._enroll_locked(self.db)
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self.reads = {"book": self.book._transaction_rows,
                      "ledger": self.ledger._transaction_rows,
                      "venue": lambda: self.replay._checkpoint_digest_in_transaction(self.db)}
        self.tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                                "hypothetical_sells", "reconciliation_guard"),
                       "ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
                       "venue": ("enrollment", "events")}
        self.command = json.dumps(["dispatch", self.intent.order_id, "SPY",
                                   "BUY", 100, "50"], separators=(",", ":"))

    def venue(self):
        return BoundedLocalReplay(self.path, account="shared-fixture",
                                  generation="genesis", max_events=8, fee="1.00")

    def owner(self):
        return _scoped_financial_write(self.db, self.reads, self.tables)

    def stage(self, tx):
        i = self.intent
        tx.apply("book", self.book._reserve_genesis_buy_locked, i.order_id,
                 PaperAccount(D(100000), D(100000), D(100000), D(0), self.session),
                 BuyProposal(i.symbol, D(i.qty), i.price, i.stop),
                 fee_budget=i.fee_budget, reconciled=True)
        tx.apply("ledger", self.ledger._create_locked, i.order_id,
                 symbol=i.symbol, side="BUY", qty=i.qty, limit_price=i.price,
                 stop_price=i.stop, now=self.now, genesis_fee_budget=i.fee_budget,
                 genesis_policy=i.policy_digest)
        return tx.check(_verify_genesis_pair, self.db, self.book, self.ledger,
                        i, self.now)

    def dispatch(self, tx):
        return tx.apply("venue", self.replay._execute_in_transaction, self.db,
                        "dispatch-fixture", self.command, transition=False)

    def dump(self):
        return tuple(self.db.iterdump())

    def test_actual_components_abort_and_exact_receipt_retry(self):
        before = self.dump()
        predecessor = self.replay.checkpoint_digest_fixture()
        with self.assertRaisesRegex(RuntimeError, "fixture abort"):
            with self.owner() as tx:
                self.assertEqual(self.stage(tx)[0].reserved_cash, D(5001))
                self.assertTrue(self.dispatch(tx)["accepted"])
                raise RuntimeError("fixture abort")
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), predecessor)
        self.assertEqual(self.venue().inspect_fixture().open_orders(), ())
        with self.owner() as tx:
            self.stage(tx)
            receipt = self.dispatch(tx)
            self.assertTrue(receipt["accepted"])
        after = self.dump()
        self.assertNotEqual(after, before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.ledger.get(self.intent.order_id).status, "CREATED")
        self.assertEqual(self.venue().inspect_fixture().account_snapshot().reserved_cash,
                         D(5001))
        with self.owner() as tx:
            self.assertEqual(self.dispatch(tx), receipt)
        self.assertEqual(self.dump(), after)
        with self.assertRaisesRegex(ValueError, "COMBINED_REPLAY_OWNER_REQUIRED"):
            self.venue().execute_fixture("dispatch-fixture", self.command)
        self.assertEqual(self.dump(), after)

    def test_sibling_trigger_denial_rolls_back_actual_components(self):
        self.db.execute("CREATE TRIGGER injected_fault AFTER INSERT ON events "
                        "BEGIN UPDATE orders SET qty=99; END")
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                self.stage(tx)
                self.dispatch(tx)
        self.assertEqual(self.dump(), before)
        self.assertFalse(self.db.in_transaction)
        self.db.execute("DROP TRIGGER injected_fault")
        with self.owner() as tx:
            self.stage(tx)
            self.assertTrue(self.dispatch(tx)["accepted"])
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))


    def test_caught_venue_abort_poisons_actual_components(self):
        # A SQL statement rejection is not itself a transaction rollback.
        # Catch outside the trusted venue primitive: the owner must still
        # refuse to commit earlier book and ledger writes.
        self.db.execute("CREATE TRIGGER injected_abort BEFORE INSERT ON events "
                        "BEGIN SELECT RAISE(ABORT, 'fixture venue abort'); END")
        before = self.dump()
        predecessor = self.replay.checkpoint_digest_fixture()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "FINANCIAL_TRANSACTION_UNUSABLE"):
            with self.owner() as tx:
                self.stage(tx)
                tx.apply("ledger", self.ledger._mark_sent_locked,
                         self.intent.order_id, now=self.now,
                         require_dispatch_slot=True)
                with self.assertRaisesRegex(sqlite3.IntegrityError,
                                            "fixture venue abort"):
                    self.dispatch(tx)
                self.assertTrue(self.db.in_transaction)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(len(self.ledger.orders()), 0)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), predecessor)
        self.assertEqual(self.venue().inspect_fixture().open_orders(), ())
        # Once the synthetic fault is removed, an exact new attempt works.
        self.db.execute("DROP TRIGGER injected_abort")
        with self.owner() as tx:
            self.stage(tx)
            self.assertTrue(self.dispatch(tx)["accepted"])
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))

    def test_scoped_sent_ack_rollback_and_exact_receipt(self):
        # Synthetic fixture only; no manager authorization or settlement.
        i = self.intent
        before = self.dump()
        predecessor = self.replay.checkpoint_digest_fixture()

        def accept(tx):
            self.stage(tx)
            sent = tx.apply("ledger", self.ledger._mark_sent_locked,
                            i.order_id, now=self.now, require_dispatch_slot=True)
            self.assertEqual(sent.status, "SENT")
            receipt = self.dispatch(tx)
            self.assertTrue(receipt["accepted"])
            self.assertEqual(receipt["client_order_id"], i.order_id)
            acked = tx.apply("ledger", self.ledger._mark_acked_locked,
                             i.order_id, receipt["broker_order_id"], now=self.now)
            self.assertEqual(acked.status, "ACKED")
            self.assertEqual(acked.broker_order_id, receipt["broker_order_id"])
            return receipt

        with self.assertRaisesRegex(RuntimeError, "LEDGER_TRANSACTION_REQUIRED"):
            self.ledger._mark_sent_locked(i.order_id, now=self.now,
                                          require_dispatch_slot=True)
        with self.assertRaisesRegex(RuntimeError, "LEDGER_TRANSACTION_REQUIRED"):
            self.ledger._mark_acked_locked(i.order_id, "fixture", now=self.now)
        with self.assertRaisesRegex(RuntimeError, "abort after ACK"):
            with self.owner() as tx:
                accept(tx)
                raise RuntimeError("abort after ACK")
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), predecessor)
        with self.owner() as tx:
            receipt = accept(tx)
        after = self.dump()
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.venue().inspect_fixture().account_snapshot().reserved_cash,
                         D(5001))
        with self.owner() as tx:
            self.assertEqual(self.dispatch(tx), receipt)
            acked = tx.apply("ledger", self.ledger._mark_acked_locked,
                             i.order_id, receipt["broker_order_id"], now=self.now)
            self.assertEqual(acked.status, "ACKED")
        self.assertEqual(self.dump(), after)
        with self.assertRaisesRegex(ValueError, "DISPATCH_STATE_CHANGED"):
            with self.owner() as tx:
                tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                         now=self.now, require_dispatch_slot=True)
        self.assertEqual(self.dump(), after)

    def test_scoped_terminal_refusal_is_read_only_and_exact(self):
        # Deliberate venue/book divergence in a synthetic fixture. A local
        # refusal does not reconcile the divergence or authorize release.
        i = self.intent
        occupied = json.dumps(["dispatch", "occupied", "SPY", "BUY",
                               1000, "99"], separators=(",", ":"))
        before = self.dump()

        def attempt(tx):
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            accepted = tx.apply("venue", self.replay._execute_in_transaction,
                                self.db, "occupied-op", occupied, transition=False)
            self.assertTrue(accepted["accepted"])
            receipt = self.dispatch(tx)
            self.assertEqual(receipt, {"accepted": False,
                                      "broker_order_id": None,
                                      "client_order_id": i.order_id,
                                      "reason": "INSUFFICIENT_CASH"})
            self.assertEqual(tx.check(
                self.replay._read_terminal_dispatch_refusal_locked,
                self.db, "dispatch-fixture", self.command), receipt)
            return receipt

        with self.assertRaisesRegex(RuntimeError, "abort refusal"):
            with self.owner() as tx:
                attempt(tx)
                raise RuntimeError("abort refusal")
        self.assertEqual(self.dump(), before)
        with self.assertRaisesRegex(ValueError, "MISSING_DISPATCH_REFUSAL"):
            with self.owner() as tx:
                tx.check(self.replay._read_terminal_dispatch_refusal_locked,
                         self.db, "dispatch-fixture", self.command)
        with self.owner() as tx:
            receipt = attempt(tx)
        committed = self.dump()
        restarted = self.venue()
        with self.owner() as tx:
            self.assertEqual(tx.check(
                restarted._read_terminal_dispatch_refusal_locked,
                self.db, "dispatch-fixture", self.command), receipt)
        for operation, command, error in (
            ("missing-op", self.command, "MISSING_DISPATCH_REFUSAL"),
            ("occupied-op", occupied, "NOT_TERMINAL_DISPATCH_REFUSAL"),
            ("dispatch-fixture", self.command.replace('"50"', '"51"'),
             "REPLAY_OPERATION_CONFLICT"),
        ):
            with self.assertRaisesRegex(ValueError, error):
                with self.owner() as tx:
                    tx.check(restarted._read_terminal_dispatch_refusal_locked,
                             self.db, operation, command)
            self.assertEqual(self.dump(), committed)
        self.assertEqual(self.ledger.get(i.order_id).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.dump(), committed)


    def test_genesis_refusal_binds_sent_order_and_reserved_cash(self):
        i = self.intent
        # Pin the expected enrollment from the test configuration before
        # replaying any receipt; it is not an external authority.
        pin = self.replay._risk_enrollment_digest()
        occupied = json.dumps(["dispatch", "occupied", "SPY", "BUY", 1000, "99"],
                              separators=(",", ":"))

        def read(tx, intent=i, operation="dispatch-fixture", enrollment=pin):
            return tx.check(_read_genesis_refusal_fixture, self.db, self.book,
                            self.ledger, self.venue(), intent, now=self.now,
                            operation_id=operation,
                            expected_enrollment_digest=enrollment)

        with self.owner() as tx:
            self.stage(tx)
        created = self.dump()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                read(tx)
        self.assertEqual(self.dump(), created)
        with self.owner() as tx:
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            tx.apply("venue", self.replay._execute_in_transaction, self.db,
                     "occupied-op", occupied, transition=False)
            receipt = self.dispatch(tx)
            self.assertFalse(receipt["accepted"])
            self.assertEqual(read(tx), receipt)
        committed = self.dump()
        with self.owner() as tx:
            self.assertEqual(read(tx), receipt)
        for wrong in (replace(i, qty=99), replace(i, price=D(51)),
                      replace(i, fee_budget=D(2)), replace(i, session_id="wrong")):
            with self.assertRaises(FinancialTransactionError):
                with self.owner() as tx:
                    read(tx, intent=wrong)
            self.assertEqual(self.dump(), committed)
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                read(tx, enrollment="0" * 64)
        with self.assertRaisesRegex(ValueError, "REPLAY_OPERATION_CONFLICT"):
            with self.owner() as tx:
                read(tx, operation="occupied-op")
        self.assertEqual(self.dump(), committed)
        self.assertEqual(self.ledger.get(i.order_id).status, "SENT")
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))

    def test_scoped_sell_refusals_and_client_conflict(self):
        # Local venue evidence only; no ledger binding or release authority.
        def command(client, side, qty, price):
            return json.dumps(["dispatch", client, "SPY", side, qty, price],
                              separators=(",", ":"))

        buy = command("seed-position", "BUY", 1, "50")
        no_shares = command("too-many-shares", "SELL", 2, "50")
        fee_short = command("fee-short", "SELL", 1, "0.50")
        conflict = command("too-many-shares", "SELL", 1, "50")
        advance = json.dumps(["advance", {"SPY": "50"}, self.now.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            def run(op, cmd):
                return tx.apply("venue", self.replay._execute_in_transaction,
                                self.db, op, cmd, transition=False)
            self.assertTrue(run("seed-buy", buy)["accepted"])
            self.assertEqual(len(run("seed-fill", advance)), 1)
            for op, cmd, reason in (
                ("shares-refusal", no_shares, "INSUFFICIENT_SHARES"),
                ("fee-refusal", fee_short, "SELL_FEE_EXCEEDS_PROCEEDS"),
                ("client-conflict", conflict, "CLIENT_ORDER_ID_CONFLICT"),
            ):
                receipt = run(op, cmd)
                self.assertFalse(receipt["accepted"])
                self.assertEqual(receipt["reason"], reason)
        before = self.dump()
        restarted = self.venue()
        for op, cmd, reason in (
            ("shares-refusal", no_shares, "INSUFFICIENT_SHARES"),
            ("fee-refusal", fee_short, "SELL_FEE_EXCEEDS_PROCEEDS"),
        ):
            with self.owner() as tx:
                receipt = tx.check(restarted._read_terminal_dispatch_refusal_locked,
                                   self.db, op, cmd)
                self.assertEqual(receipt["reason"], reason)
                self.assertFalse(receipt["accepted"])
                self.assertIsNone(receipt["broker_order_id"])
            self.assertEqual(self.dump(), before)
        with self.assertRaisesRegex(ValueError, "NOT_TERMINAL_DISPATCH_REFUSAL"):
            with self.owner() as tx:
                tx.check(restarted._read_terminal_dispatch_refusal_locked,
                         self.db, "client-conflict", conflict)
        with self.assertRaisesRegex(ValueError, "REPLAY_OPERATION_CONFLICT"):
            with self.owner() as tx:
                tx.check(restarted._read_terminal_dispatch_refusal_locked,
                         self.db, "shares-refusal", conflict)
        wrong_account = BoundedLocalReplay(self.path, account="wrong-account",
                                           generation="genesis", max_events=8,
                                           fee="1.00")
        with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
            with self.owner() as tx:
                tx.check(wrong_account._read_terminal_dispatch_refusal_locked,
                         self.db, "shares-refusal", no_shares)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(len(self.ledger.orders()), 0)

    def test_corrupt_refusal_history_fails_closed(self):
        command = json.dumps(["dispatch", "no-position", "SPY", "SELL", 1, "50"],
                             separators=(",", ":"))
        with self.owner() as tx:
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "refusal", command, transition=False)
            self.assertEqual(receipt["reason"], "INSUFFICIENT_SHARES")
        # Deliberate out-of-band corruption of a local fixture, not a trusted
        # financial mutation. The replay chain must reject it without repair.
        self.db.execute("UPDATE events SET receipt=? WHERE operation=?",
                        ('{}', "refusal"))
        before = self.dump()
        with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_DIGEST"):
            with self.owner() as tx:
                tx.check(self.replay._read_terminal_dispatch_refusal_locked,
                         self.db, "refusal", command)
        self.assertEqual(self.dump(), before)
        self.assertFalse(self.db.in_transaction)

    def test_local_full_fill_evidence_is_exact_read_only_and_restartable(self):
        from alphora._local_fill_evidence import _read_local_full_fill_locked

        i = self.intent
        pin = self.replay._risk_enrollment_digest()
        advance = json.dumps(["advance", {"SPY": "50"}, self.now.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            self.assertTrue(ack["accepted"])
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=self.now)
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                         self.replay, i.order_id, operation_id="fill-op",
                         command_json=advance, expected_enrollment_digest=pin)
        self.assertEqual(self.dump(), before)
        with self.owner() as tx:
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "fill-op", advance, transition=False)
            self.assertEqual(len(receipt), 1)
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.replay, i.order_id, operation_id="fill-op",
                            command_json=advance, expected_enrollment_digest=pin)
            self.assertEqual(fill.fill_id, receipt[0]["fill_id"])
            self.assertEqual((fill.qty, fill.price, fill.fee), (100, D(50), D(1)))
        committed = self.dump()
        restarted = self.venue()
        with self.owner() as tx:
            self.assertEqual(tx.check(_read_local_full_fill_locked, self.db,
                self.ledger, restarted, i.order_id, operation_id="fill-op",
                command_json=advance, expected_enrollment_digest=pin), fill)
        for operation, command, enrollment in (
            ("missing", advance, pin),
            ("dispatch-fixture", advance, pin),
            ("fill-op", advance.replace('"50"', '"49"'), pin),
            ("fill-op", advance, "0" * 64),
        ):
            with self.assertRaises(FinancialTransactionError):
                with self.owner() as tx:
                    tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                             restarted, i.order_id, operation_id=operation,
                             command_json=command, expected_enrollment_digest=enrollment)
            self.assertEqual(self.dump(), committed)
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.dump(), committed)
        # A modified persisted receipt cannot be adopted or repaired.
        self.db.execute("UPDATE events SET receipt=? WHERE operation=?",
                        ("[]", "fill-op"))
        corrupt = self.dump()
        with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_DIGEST"):
            with self.owner() as tx:
                tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                         restarted, i.order_id, operation_id="fill-op",
                         command_json=advance, expected_enrollment_digest=pin)
        self.assertEqual(self.dump(), corrupt)

    def test_local_full_sell_evidence_and_foreign_ledger_identity(self):
        from alphora._local_fill_evidence import _read_local_full_fill_locked
        from datetime import timedelta

        # Intentional book/venue divergence: read-only evidence is not
        # reconciliation, protective SELL authorization, or settlement.
        order_id, foreign_id = "b" * 64, "c" * 64
        pin = self.replay._risk_enrollment_digest()
        def command(value):
            return json.dumps(value, separators=(",", ":"))
        later = self.now + timedelta(minutes=1)
        fill_command = command(["advance", {"SPY": "55"}, later.isoformat()])
        with self.owner() as tx:
            def run(operation, value):
                return tx.apply("venue", self.replay._execute_in_transaction,
                                self.db, operation, command(value), transition=False)
            self.assertTrue(run("seed-buy", ["dispatch", "seed", "SPY",
                                              "BUY", 2, "50"])["accepted"])
            self.assertEqual(len(run("seed-fill", ["advance", {"SPY": "50"},
                                                    self.now.isoformat()])), 1)
            ack = run("sell", ["dispatch", order_id, "SPY", "SELL", 2, "55"])
            self.assertTrue(ack["accepted"])
            for ident, broker_id in ((order_id, ack["broker_order_id"]),
                                     (foreign_id, "foreign-broker-order")):
                tx.apply("ledger", self.ledger._create_locked, ident,
                         symbol="SPY", side="SELL", qty=2, limit_price=D(55),
                         now=self.now)
                tx.apply("ledger", self.ledger._mark_sent_locked, ident,
                         now=self.now, require_dispatch_slot=True)
                tx.apply("ledger", self.ledger._mark_acked_locked, ident,
                         broker_id, now=self.now)
            receipt = run("sell-fill", json.loads(fill_command))
            self.assertEqual(len(receipt), 1)
        before = self.dump()
        with self.owner() as tx:
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.replay, order_id, operation_id="sell-fill",
                            command_json=fill_command, expected_enrollment_digest=pin)
            self.assertEqual((fill.side, fill.qty, fill.price, fill.fee),
                             ("SELL", 2, D(55), D(1)))
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                         self.replay, foreign_id, operation_id="sell-fill",
                         command_json=fill_command, expected_enrollment_digest=pin)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.book.snapshot().cash, D(100000))
        self.assertEqual(self.ledger.get(order_id).status, "ACKED")

    def test_local_fill_occurrence_precedes_delayed_ack_processing(self):
        from alphora._local_fill_evidence import _read_local_full_fill_locked
        from datetime import timedelta

        i = self.intent
        pin = self.replay._risk_enrollment_digest()
        at = self.now + timedelta(minutes=1)
        ack_at = at + timedelta(minutes=1)
        advance = json.dumps(["advance", {"SPY": "50"}, at.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            self.assertTrue(ack["accepted"])
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "delayed-ack-fill", advance, transition=False)
            self.assertEqual(len(receipt), 1)
        # Persist the ACK later, after the venue receipt is already durable.
        with self.owner() as tx:
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=ack_at)
        before = self.dump()
        with self.owner() as tx:
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), i.order_id, operation_id="delayed-ack-fill",
                            command_json=advance, expected_enrollment_digest=pin)
        self.assertEqual(fill.occurred_at, at)
        self.assertEqual(fill.fill_id, receipt[0]["fill_id"])
        self.assertEqual(self.ledger.get(i.order_id).updated_at, ack_at)
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.dump(), before)

    def test_local_fill_occurrence_before_sent_is_rejected(self):
        from alphora._local_fill_evidence import _read_local_full_fill_locked
        from datetime import timedelta

        i = self.intent
        pin = self.replay._risk_enrollment_digest()
        sent_at = self.now + timedelta(minutes=1)
        advance = json.dumps(["advance", {"SPY": "50"}, self.now.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=sent_at, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            self.assertTrue(ack["accepted"])
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "pre-sent-fill", advance, transition=False)
            self.assertEqual(len(receipt), 1)
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=sent_at)
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                         self.replay, i.order_id, operation_id="pre-sent-fill",
                         command_json=advance, expected_enrollment_digest=pin)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")

    def test_persisted_buy_fill_atomic_posting_and_rollback_fixture(self):
        # Composition evidence only: venue already incurred the synthetic fill.
        # No new dispatch or venue advance during posting; no runtime admission.
        from alphora._local_fill_evidence import _read_local_full_fill_locked
        from datetime import timedelta

        i = self.intent
        pin = self.replay._risk_enrollment_digest()
        occurred = self.now + timedelta(minutes=1)
        ack_at = occurred + timedelta(minutes=1)
        processed = ack_at + timedelta(minutes=1)
        advance = json.dumps(["advance", {"SPY": "50"}, occurred.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            self.assertTrue(ack["accepted"])
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "posting-fill", advance, transition=False)
            self.assertEqual(len(receipt), 1)
        with self.owner() as tx:
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=ack_at)
        before = self.dump()
        venue_before = self.venue().checkpoint_digest_fixture()

        def post(tx, *, now):
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), i.order_id, operation_id="posting-fill",
                            command_json=advance, expected_enrollment_digest=pin)
            self.assertEqual(fill.fill_id, receipt[0]["fill_id"])
            tx.apply("book", self.book._record_checked_buy_fill_locked,
                     i.order_id, fill.fill_id, fill.qty, fill.price,
                     fee=fill.fee, expected_order=(i.symbol, i.qty, i.price, i.stop))
            return tx.apply("ledger", self.ledger._record_fill_locked,
                            i.order_id, fill.fill_id, fill.qty, fill.price,
                            fee=fill.fee, occurred_at=fill.occurred_at, now=now)

        # A real ledger validation failure after the book write must poison
        # the shared owner even if the fixture caller catches the error.
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                with self.assertRaisesRegex(ValueError, "INVALID_TIMESTAMP"):
                    post(tx, now=self.now - timedelta(minutes=1))
        self.assertEqual(self.dump(), before)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_before)

        # Abort after both provisional writes, before commit.
        with self.assertRaisesRegex(RuntimeError, "posting abort"):
            with self.owner() as tx:
                self.assertEqual(post(tx, now=processed).status, "FILLED")
                raise RuntimeError("posting abort")
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")

        # Re-read the same persisted receipt and commit both accounting writes.
        with self.owner() as tx:
            self.assertEqual(post(tx, now=processed).status, "FILLED")
        state = self.book.snapshot()
        self.assertEqual(state.cash, D(94999))
        self.assertEqual(state.reserved_cash, D(0))
        self.assertEqual(state.positions, (("SPY", 100, D(5001)),))
        self.assertEqual(self.ledger.get(i.order_id).updated_at, processed)
        fills = self.ledger.fills(i.order_id)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].occurred_at, occurred)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_before)

        # No second posting. The current evidence contract explicitly rejects
        # a FILLED ledger; this is not yet idempotent success recovery.
        settled = self.dump()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                post(tx, now=processed)
        self.assertEqual(self.dump(), settled)


    def test_restricted_buy_posting_exact_retry_and_conflict(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from datetime import timedelta

        i = self.intent
        pin = self.replay._risk_enrollment_digest()
        at = self.now + timedelta(minutes=1)
        ack_at = at + timedelta(minutes=1)
        processed = ack_at + timedelta(minutes=1)
        advance = json.dumps(["advance", {"SPY": "50"}, at.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            self.assertTrue(ack["accepted"])
            tx.apply("venue", self.replay._execute_in_transaction,
                     self.db, "owned-posting-fill", advance, transition=False)
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=ack_at)
        before = self.dump()
        venue_before = self.venue().checkpoint_digest_fixture()

        def post(**overrides):
            kwargs = dict(operation_id="owned-posting-fill",
                          command_json=advance, expected_enrollment_digest=pin,
                          now=processed)
            kwargs.update(overrides)
            return _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), i.order_id, **kwargs)

        with self.assertRaises(FinancialTransactionError):
            post(now=self.now)
        self.assertEqual(self.dump(), before)
        result = post()
        self.assertEqual(result.status, "FILLED")
        self.assertEqual(result.updated_at, processed)
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(5001)),))
        settled = self.dump()
        self.assertEqual(post(now=processed + timedelta(minutes=1)), result)
        self.assertEqual(self.dump(), settled)
        for overrides in (dict(operation_id="missing"),
                          dict(expected_enrollment_digest="0" * 64),
                          dict(command_json=advance.replace('"50"', '"49"'))):
            with self.assertRaises(FinancialTransactionError):
                post(**overrides)
            self.assertEqual(self.dump(), settled)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_before)


    def _stage_restricted_buy_recovery(self):
        from datetime import timedelta
        i = self.intent
        at = self.now + timedelta(minutes=1)
        ack_at = at + timedelta(minutes=1)
        advance = json.dumps(["advance", {"SPY": "50"}, at.isoformat()],
                             separators=(",", ":"))
        pin = self.replay._risk_enrollment_digest()
        with self.owner() as tx:
            self.stage(tx)
            tx.apply("ledger", self.ledger._mark_sent_locked, i.order_id,
                     now=self.now, require_dispatch_slot=True)
            ack = self.dispatch(tx)
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "recovery-fill", advance, transition=False)
            self.assertEqual(len(receipt), 1)
            tx.apply("ledger", self.ledger._mark_acked_locked, i.order_id,
                     ack["broker_order_id"], now=ack_at)
        return dict(operation_id="recovery-fill", command_json=advance,
                    expected_enrollment_digest=pin,
                    now=ack_at + timedelta(minutes=1))

    def test_restricted_buy_posting_cold_reopen_exact_retry(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from datetime import timedelta
        args = self._stage_restricted_buy_recovery()
        i = self.intent
        result = _post_genesis_buy_fixture(
            self.book, self.ledger, self.venue(), i.order_id, **args)
        settled = self.dump()
        venue_pin = self.venue().checkpoint_digest_fixture()
        self.book.close()
        # Reopen both actual components from disk, not cached objects.
        book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(book.close)
        ledger = OrderLedger(self.path, session_id=self.session)
        ledger.close()
        ledger._db = book._db
        self.assertEqual(tuple(book._db.iterdump()), settled)
        retry = _post_genesis_buy_fixture(
            book, ledger, self.venue(), i.order_id,
            **dict(args, now=args["now"] + timedelta(minutes=5)))
        self.assertEqual(retry, result)
        self.assertEqual(ledger.get(i.order_id).updated_at, args["now"])
        self.assertEqual(book.snapshot().cash, D(94999))
        self.assertEqual(book.snapshot().positions, (("SPY", 100, D(5001)),))
        self.assertEqual(tuple(book._db.iterdump()), settled)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_buy_posting_ledger_sql_failure_rolls_back(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        args = self._stage_restricted_buy_recovery()
        i = self.intent
        # A prohibited trigger write during ledger insertion after book
        # posting must abort the entire transaction.
        self.db.execute("CREATE TRIGGER injected_fill_fault AFTER INSERT ON order_fills "
                        "BEGIN UPDATE buy_intents SET filled=0; END")
        before = self.dump()
        venue_pin = self.venue().checkpoint_digest_fixture()
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), i.order_id, **args)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
        self.db.execute("DROP TRIGGER injected_fill_fault")
        self.assertEqual(_post_genesis_buy_fixture(
            self.book, self.ledger, self.venue(), i.order_id, **args).status, "FILLED")

    def test_restricted_buy_posting_rejects_one_sided_book(self):
        from alphora._local_fill_evidence import (
            _post_genesis_buy_fixture, _read_local_full_fill_locked,
        )
        args = self._stage_restricted_buy_recovery()
        i = self.intent
        # Persist a valid but one-sided book posting as a negative fixture.
        with self.owner() as tx:
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), i.order_id,
                            **{k: v for k, v in args.items() if k != "now"})
            tx.apply("book", self.book._record_checked_buy_fill_locked,
                     i.order_id, fill.fill_id, fill.qty, fill.price,
                     fee=fill.fee, expected_order=(i.symbol, i.qty, i.price, i.stop))
        before = self.dump()
        venue_pin = self.venue().checkpoint_digest_fixture()
        self.assertEqual(self.ledger.get(i.order_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(94999))
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), i.order_id, **args)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)


    def test_restricted_buy_posting_rejects_one_sided_ledger(self):
        from alphora._local_fill_evidence import (
            _post_genesis_buy_fixture, _read_local_full_fill_locked,
        )
        args = self._stage_restricted_buy_recovery()
        i = self.intent
        with self.owner() as tx:
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), i.order_id,
                            **{k: v for k, v in args.items() if k != "now"})
            tx.apply("ledger", self.ledger._record_fill_locked,
                     i.order_id, fill.fill_id, fill.qty, fill.price,
                     fee=fill.fee, occurred_at=fill.occurred_at, now=args["now"])
        before = self.dump()
        venue_pin = self.venue().checkpoint_digest_fixture()
        self.assertEqual(self.ledger.get(i.order_id).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D(100000))
        self.assertEqual(self.book.snapshot().reserved_cash, D(5001))
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), i.order_id, **args)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_buy_posting_process_exit_after_commit(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from datetime import timedelta
        import subprocess
        import sys

        args = self._stage_restricted_buy_recovery()
        i = self.intent
        venue_pin = self.venue().checkpoint_digest_fixture()
        self.book.close()
        # A separate interpreter commits, then exits without returning a
        # settlement result or running connection cleanup. The parent must
        # recover the persisted original outcome, not issue another fill.
        child = """
import os
import sys
from datetime import datetime
from alphora._local_fill_evidence import _post_genesis_buy_fixture
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
path, session, order_id, operation, command, pin, now = sys.argv[1:]
book = OfflineReservations(path, session_id=session)
ledger = OrderLedger(path, session_id=session)
ledger.close()
ledger._db = book._db
venue = BoundedLocalReplay(path, account="shared-fixture",
                          generation="genesis", max_events=8, fee="1.00")
result = _post_genesis_buy_fixture(
    book, ledger, venue, order_id, operation_id=operation,
    command_json=command, expected_enrollment_digest=pin,
    now=datetime.fromisoformat(now))
if result.status != "FILLED" or book._db.in_transaction:
    raise RuntimeError("settlement not committed")
os._exit(73)
"""
        proc = subprocess.run(
            [sys.executable, "-c", child, str(self.path), self.session,
             i.order_id, args["operation_id"], args["command_json"],
             args["expected_enrollment_digest"], args["now"].isoformat()],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 73, proc.stderr)
        self.assertEqual(proc.stdout, "")
        book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(book.close)
        ledger = OrderLedger(self.path, session_id=self.session)
        ledger.close()
        ledger._db = book._db
        original = ledger.get(i.order_id)
        self.assertEqual(original.status, "FILLED")
        self.assertEqual(original.updated_at, args["now"])
        self.assertEqual(book.snapshot().cash, D(94999))
        self.assertEqual(book.snapshot().reserved_cash, D(0))
        self.assertEqual(book.snapshot().positions, (("SPY", 100, D(5001)),))
        self.assertEqual(len(ledger.fills(i.order_id)), 1)
        settled = tuple(book._db.iterdump())
        retry = _post_genesis_buy_fixture(
            book, ledger, self.venue(), i.order_id,
            **dict(args, now=args["now"] + timedelta(minutes=5)))
        self.assertEqual(retry, original)
        self.assertEqual(tuple(book._db.iterdump()), settled)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)


    def test_restricted_buy_posting_read_only_retry_preserves_halt(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from datetime import timedelta

        args = self._stage_restricted_buy_recovery()
        i = self.intent

        def post(**overrides):
            return _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), i.order_id,
                **dict(args, **overrides))

        original = post()
        venue_pin = self.venue().checkpoint_digest_fixture()
        self.book.halt()
        # Exact retrieval is not risk admission or a second posting.
        # Exercise the persistent halt independently of the guard.
        for guard in ("CLEAR", "CHECKING", "FATAL"):
            if guard == "CHECKING":
                self.assertIsNotNone(self.book.begin_reconciliation())
            elif guard == "FATAL":
                self.book.finish_reconciliation(None, fatal=True)
            before = self.dump()
            self.assertEqual(self.book._guard_state()[0], guard)
            self.assertTrue(self.book.snapshot().halted)
            self.assertEqual(post(now=args["now"] + timedelta(minutes=5)), original)
            with self.assertRaises(FinancialTransactionError):
                post(command_json=args["command_json"].replace('"50"', '"49"'))
            self.assertEqual(self.dump(), before)
            self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
            self.assertEqual(self.book.snapshot().cash, D(94999))
            self.assertEqual(len(self.ledger.fills(i.order_id)), 1)

    def test_restricted_buy_posting_unsettled_halt_still_blocks(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture

        args = self._stage_restricted_buy_recovery()
        self.book.halt()
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_buy_fixture(
                self.book, self.ledger, self.venue(), self.intent.order_id, **args)
        self.assertEqual(self.dump(), before)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.ledger.get(self.intent.order_id).status, "ACKED")


    def test_restricted_buy_posting_concurrent_exact_and_conflicting_retries(self):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from concurrent.futures import ThreadPoolExecutor
        from datetime import timedelta
        from threading import Barrier, Event, Lock

        args = self._stage_restricted_buy_recovery()
        order_id = self.intent.order_id
        venue_pin = self.venue().checkpoint_digest_fixture()
        initialized = Barrier(3, timeout=10)
        setup_lock = Lock()
        committing = Event()
        contender_begins = [Event(), Event()]
        overlap = []

        def worker(role):
            # Each contender owns its own file-backed connection. Serialize
            # constructors only; no application lock surrounds settlement.
            with setup_lock:
                book = OfflineReservations(self.path, session_id=self.session)
                ledger = OrderLedger(self.path, session_id=self.session)
                ledger.close()
                ledger._db = book._db
                book._db.execute("PRAGMA busy_timeout=10000")
            try:
                initialized.wait()

                def trace(statement):
                    sql = statement.strip().upper()
                    if role == 0 and sql == "COMMIT":
                        # The first owner still holds its writer transaction.
                        # Pause at the actual SQLite commit boundary until
                        # both contenders attempt BEGIN IMMEDIATE.
                        committing.set()
                        overlap.append(all(e.wait(3) for e in contender_begins))
                    elif role != 0 and sql == "BEGIN IMMEDIATE":
                        contender_begins[role - 1].set()

                book._db.set_trace_callback(trace)
                if role != 0:
                    self.assertTrue(committing.wait(10))
                request = dict(args)
                if role != 0:
                    request["now"] += timedelta(minutes=role)
                if role == 2:
                    request["command_json"] = request["command_json"].replace(
                        '"50"', '"49"')
                try:
                    result = _post_genesis_buy_fixture(
                        book, ledger, self.venue(), order_id, **request)
                except FinancialTransactionError as exc:
                    self.assertFalse(book._db.in_transaction)
                    if role != 2:
                        raise
                    return str(exc)
                self.assertFalse(book._db.in_transaction)
                return result
            finally:
                book._db.set_trace_callback(None)
                book.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(worker, role) for role in range(3)]
            original, retry, conflict = [f.result(timeout=30) for f in futures]

        self.assertEqual(overlap, [True], "both contenders must attempt the lock")
        self.assertEqual(original.status, "FILLED")
        self.assertEqual(original.updated_at, args["now"])
        self.assertEqual(retry, original)
        self.assertEqual(conflict, "LOCAL_FILL_EVIDENCE_MISMATCH")
        self.assertEqual(self.ledger.get(order_id), original)
        self.assertEqual(len(self.ledger.fills(order_id)), 1)
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(5001)),))
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
        settled = self.dump()
        self.assertEqual(_post_genesis_buy_fixture(
            self.book, self.ledger, self.venue(), order_id, **args), original)
        self.assertEqual(self.dump(), settled)


    def _stage_restricted_sell_recovery(self, sell_qty=100):
        from alphora._local_fill_evidence import _post_genesis_buy_fixture
        from datetime import timedelta

        # Restricted, synthetic single-position fixture. Seed both the
        # ledger and book from the same durable BUY receipt, not a fake
        # holdings row. No runtime dispatch or halt override is authorized.
        buy_args = self._stage_restricted_buy_recovery()
        buy_id = self.intent.order_id
        buy_result = _post_genesis_buy_fixture(
            self.book, self.ledger, self.venue(), buy_id, **buy_args)
        self.assertEqual(buy_result.status, "FILLED")
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(5001)),))
        self.assertEqual(self.book.snapshot().cash, D(94999))

        sell_id = "b" * 64
        sent = buy_args["now"] + timedelta(minutes=1)
        occurred = sent + timedelta(minutes=1)
        ack_at = occurred + timedelta(minutes=1)
        processed = ack_at + timedelta(minutes=1)
        dispatch = json.dumps(["dispatch", sell_id, "SPY", "SELL", sell_qty, "55"],
                              separators=(",", ":"))
        advance = json.dumps(["advance", {"SPY": "55"}, occurred.isoformat()],
                             separators=(",", ":"))
        with self.owner() as tx:
            tx.apply("ledger", self.ledger._create_locked, sell_id,
                     symbol="SPY", side="SELL", qty=sell_qty, limit_price=D(55), now=sent)
            tx.apply("ledger", self.ledger._mark_sent_locked, sell_id,
                     now=sent, require_dispatch_slot=True)
            ack = tx.apply("venue", self.replay._execute_in_transaction,
                           self.db, "sell-posting-dispatch", dispatch, transition=False)
            self.assertTrue(ack["accepted"])
            receipt = tx.apply("venue", self.replay._execute_in_transaction,
                               self.db, "sell-posting-fill", advance, transition=False)
            self.assertEqual(len(receipt), 1)
            tx.apply("ledger", self.ledger._mark_acked_locked, sell_id,
                     ack["broker_order_id"], now=ack_at)

        venue_pin = self.venue().checkpoint_digest_fixture()
        evidence = dict(operation_id="sell-posting-fill", command_json=advance,
                        expected_enrollment_digest=buy_args["expected_enrollment_digest"])

        return buy_args, buy_id, buy_result, sell_id, occurred, processed, evidence, venue_pin

    def test_persisted_full_sell_atomic_accounting_and_rollback_fixture(self):
        from alphora._local_fill_evidence import _read_local_full_fill_locked
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()

        def post(tx):
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), sell_id, **evidence)
            self.assertEqual((fill.side, fill.qty, fill.price, fill.fee),
                             ("SELL", 100, D(55), D(1)))
            state = tx.apply("book", self.book._record_checked_sell_fill_locked,
                             fill.fill_id, fill.symbol, fill.qty, fill.price,
                             fee=fill.fee)
            result = tx.apply("ledger", self.ledger._record_fill_locked,
                              sell_id, fill.fill_id, fill.qty, fill.price,
                              fee=fill.fee, occurred_at=fill.occurred_at,
                              now=processed)
            self.assertEqual(state.cash, D(100498))
            self.assertEqual(state.positions, ())
            self.assertEqual(state.realized_pnl, D(498))
            self.assertEqual(result.status, "FILLED")
            self.assertEqual(result.updated_at, processed)
            return result

        before = self.dump()
        # Both provisional writes must disappear on an outer rollback.
        with self.assertRaisesRegex(RuntimeError, "sell posting abort"):
            with self.owner() as tx:
                post(tx)
                raise RuntimeError("sell posting abort")
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

        # Retry accounting for the existing receipt, not venue execution.
        with self.owner() as tx:
            result = post(tx)
        self.assertEqual(self.ledger.get(sell_id), result)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.book.snapshot().cash, D(100498))
        self.assertEqual(self.book.snapshot().realized_pnl, D(498))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, ())
        fills = self.ledger.fills(sell_id)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].occurred_at, occurred)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
        settled = self.dump()
        with self.owner() as tx:
            fill = tx.check(_read_local_full_fill_locked, self.db, self.ledger,
                            self.venue(), sell_id, _allow_settled=True, **evidence)
            self.assertEqual(fill.fill_id, fills[0].fill_id)
        self.assertEqual(self.dump(), settled)


    def test_restricted_sell_posting_exact_retry_and_conflict(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        from datetime import timedelta
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])

        def post(**overrides):
            return _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id,
                **dict(args, **overrides))

        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            post(buy_operation_id="missing-buy")
        self.assertEqual(self.dump(), before)
        result = post()
        self.assertEqual(result.status, "FILLED")
        self.assertEqual(result.updated_at, processed)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.book.snapshot().cash, D(100498))
        self.assertEqual(self.book.snapshot().realized_pnl, D(498))
        self.assertEqual(self.book.snapshot().positions, ())
        self.assertEqual(len(self.ledger.fills(sell_id)), 1)
        self.assertEqual(self.ledger.fills(sell_id)[0].occurred_at, occurred)
        settled = self.dump()
        self.assertEqual(post(now=processed + timedelta(minutes=1)), result)
        with self.assertRaises(FinancialTransactionError):
            post(command_json=args["command_json"].replace('"55"', '"56"'))
        self.assertEqual(self.dump(), settled)
        self.book.halt()
        self.assertIsNotNone(self.book.begin_reconciliation())
        guarded = self.dump()
        self.assertEqual(post(), result)
        self.assertEqual(self.dump(), guarded)
        self.assertTrue(self.book.snapshot().halted)
        self.assertEqual(self.book._guard_state()[0], "CHECKING")
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_sell_posting_unsettled_halt_blocks_fixture(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        self.book.halt()
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id,
                **dict(evidence, now=processed, buy_order_id=buy_id,
                       buy_operation_id=buy_args["operation_id"],
                       buy_command_json=buy_args["command_json"]))
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_sell_posting_ledger_sql_failure_rolls_back(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])
        # The ledger step occurs after the book step. Deny a cross-scope
        # trigger write and verify the entire financial transaction rolls back.
        self.db.execute("CREATE TRIGGER injected_sell_fill_fault "
                        "AFTER INSERT ON order_fills "
                        "BEGIN UPDATE buy_intents SET filled=0; END")
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id, **args)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(len(self.ledger.fills(sell_id)), 0)
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(5001)),))
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
        self.db.execute("DROP TRIGGER injected_sell_fill_fault")
        result = _post_genesis_sell_fixture(
            self.book, self.ledger, self.venue(), sell_id, **args)
        self.assertEqual(result.status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D(100498))
        self.assertEqual(self.book.snapshot().realized_pnl, D(498))
        self.assertEqual(len(self.ledger.fills(sell_id)), 1)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_sell_posting_cold_reopen_exact_retry(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        from datetime import timedelta
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])
        original = _post_genesis_sell_fixture(
            self.book, self.ledger, self.venue(), sell_id, **args)
        settled = self.dump()
        self.book.close()
        book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(book.close)
        ledger = OrderLedger(self.path, session_id=self.session)
        ledger.close()
        ledger._db = book._db
        self.assertEqual(tuple(book._db.iterdump()), settled)
        retry = _post_genesis_sell_fixture(
            book, ledger, self.venue(), sell_id,
            **dict(args, now=processed + timedelta(minutes=5)))
        self.assertEqual(retry, original)
        self.assertEqual(ledger.get(buy_id), buy_result)
        self.assertEqual(ledger.get(sell_id).updated_at, processed)
        self.assertEqual(len(ledger.fills(sell_id)), 1)
        self.assertEqual(book.snapshot().cash, D(100498))
        self.assertEqual(book.snapshot().realized_pnl, D(498))
        self.assertEqual(book.snapshot().positions, ())
        self.assertEqual(book.snapshot().reserved_cash, D(0))
        self.assertEqual(tuple(book._db.iterdump()), settled)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_sell_posting_unsettled_quarantine_blocks_fixture(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])
        self.assertFalse(self.book.snapshot().halted)
        self.assertIsNotNone(self.book.begin_reconciliation())
        self.assertEqual(self.book._guard_state()[0], "CHECKING")
        before = self.dump()
        with self.assertRaises(FinancialTransactionError):
            _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id, **args)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)


    def test_restricted_sell_posting_process_exit_after_commit(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        from datetime import timedelta
        import subprocess
        import sys

        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])
        self.book.close()
        # Exit the child after durable commit, before returning any receipt.
        child = """
import os
import sys
from datetime import datetime
from alphora._local_fill_evidence import _post_genesis_sell_fixture
from alphora.broker.bounded_local_replay import BoundedLocalReplay
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
(path, session, sell_id, operation, command, pin, now,
 buy_id, buy_operation, buy_command) = sys.argv[1:]
book = OfflineReservations(path, session_id=session)
ledger = OrderLedger(path, session_id=session)
ledger.close()
ledger._db = book._db
venue = BoundedLocalReplay(path, account="shared-fixture",
                          generation="genesis", max_events=8, fee="1.00")
result = _post_genesis_sell_fixture(
    book, ledger, venue, sell_id, operation_id=operation,
    command_json=command, expected_enrollment_digest=pin,
    now=datetime.fromisoformat(now), buy_order_id=buy_id,
    buy_operation_id=buy_operation, buy_command_json=buy_command)
if result.status != "FILLED" or book._db.in_transaction:
    raise RuntimeError("settlement not committed")
os._exit(73)
"""
        proc = subprocess.run(
            [sys.executable, "-c", child, str(self.path), self.session,
             sell_id, args["operation_id"], args["command_json"],
             args["expected_enrollment_digest"], processed.isoformat(),
             buy_id, args["buy_operation_id"], args["buy_command_json"]],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 73, proc.stderr)
        self.assertEqual(proc.stdout, "")
        book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(book.close)
        ledger = OrderLedger(self.path, session_id=self.session)
        ledger.close()
        ledger._db = book._db
        original = ledger.get(sell_id)
        self.assertEqual(original.status, "FILLED")
        self.assertEqual(original.updated_at, processed)
        self.assertEqual(ledger.get(buy_id), buy_result)
        self.assertEqual(len(ledger.fills(sell_id)), 1)
        self.assertEqual(ledger.fills(sell_id)[0].occurred_at, occurred)
        self.assertEqual(book.snapshot().cash, D(100498))
        self.assertEqual(book.snapshot().realized_pnl, D(498))
        self.assertEqual(book.snapshot().positions, ())
        self.assertEqual(book.snapshot().reserved_cash, D(0))
        settled = tuple(book._db.iterdump())
        retry = _post_genesis_sell_fixture(
            book, ledger, self.venue(), sell_id,
            **dict(args, now=processed + timedelta(minutes=5)))
        self.assertEqual(retry, original)
        self.assertEqual(tuple(book._db.iterdump()), settled)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)


    def test_restricted_sell_posting_concurrent_exact_and_conflicting_retries(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        from concurrent.futures import ThreadPoolExecutor
        from datetime import timedelta
        from threading import Barrier, Event, Lock

        (buy_args, buy_id, buy_result, order_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        args = dict(evidence, now=processed, buy_order_id=buy_id,
                    buy_operation_id=buy_args["operation_id"],
                    buy_command_json=buy_args["command_json"])
        initialized = Barrier(3, timeout=10)
        setup_lock = Lock()
        committing = Event()
        contender_begins = [Event(), Event()]
        overlap = []

        def worker(role):
            # Each contender owns its own file-backed connection. Serialize
            # constructors only; no application lock surrounds settlement.
            with setup_lock:
                book = OfflineReservations(self.path, session_id=self.session)
                ledger = OrderLedger(self.path, session_id=self.session)
                ledger.close()
                ledger._db = book._db
                book._db.execute("PRAGMA busy_timeout=10000")
            try:
                initialized.wait()

                def trace(statement):
                    sql = statement.strip().upper()
                    if role == 0 and sql == "COMMIT":
                        # The first owner still holds its writer transaction.
                        # Pause at the actual SQLite commit boundary until
                        # both contenders attempt BEGIN IMMEDIATE.
                        committing.set()
                        overlap.append(all(e.wait(3) for e in contender_begins))
                    elif role != 0 and sql == "BEGIN IMMEDIATE":
                        contender_begins[role - 1].set()

                book._db.set_trace_callback(trace)
                if role != 0:
                    self.assertTrue(committing.wait(10))
                request = dict(args)
                if role != 0:
                    request["now"] += timedelta(minutes=role)
                if role == 2:
                    request["command_json"] = request["command_json"].replace(
                        '"55"', '"56"')
                try:
                    result = _post_genesis_sell_fixture(
                        book, ledger, self.venue(), order_id, **request)
                except FinancialTransactionError as exc:
                    self.assertFalse(book._db.in_transaction)
                    if role != 2:
                        raise
                    return str(exc)
                self.assertFalse(book._db.in_transaction)
                return result
            finally:
                book._db.set_trace_callback(None)
                book.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(worker, role) for role in range(3)]
            original, retry, conflict = [f.result(timeout=30) for f in futures]

        self.assertEqual(overlap, [True], "both contenders must attempt the lock")
        self.assertEqual(original.status, "FILLED")
        self.assertEqual(original.updated_at, args["now"])
        self.assertEqual(retry, original)
        self.assertEqual(conflict, "LOCAL_FILL_EVIDENCE_MISMATCH")
        self.assertEqual(self.ledger.get(order_id), original)
        self.assertEqual(len(self.ledger.fills(order_id)), 1)
        self.assertEqual(self.book.snapshot().cash, D(100498))
        self.assertEqual(self.book.snapshot().reserved_cash, D(0))
        self.assertEqual(self.book.snapshot().positions, ())
        self.assertEqual(self.book.snapshot().realized_pnl, D(498))
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.ledger.fills(order_id)[0].occurred_at, occurred)
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
        settled = self.dump()
        self.assertEqual(_post_genesis_sell_fixture(
            self.book, self.ledger, self.venue(), order_id, **args), original)
        self.assertEqual(self.dump(), settled)

    def test_restricted_sell_posting_rejects_partial_liquidation(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        # A fully filled smaller SELL order is not a full liquidation of
        # the acquired position. Both receipts are genuine synthetic evidence.
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery(sell_qty=40)
        before = self.dump()
        self.assertEqual(self.ledger.get(sell_id).qty, 40)
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(5001)),))
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FILL_EVIDENCE_MISMATCH"):
            _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id,
                **dict(evidence, now=processed, buy_order_id=buy_id,
                       buy_operation_id=buy_args["operation_id"],
                       buy_command_json=buy_args["command_json"]))
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)

    def test_restricted_sell_posting_rejects_unrelated_order_history(self):
        from alphora._local_fill_evidence import _post_genesis_sell_fixture
        (buy_args, buy_id, buy_result, sell_id, occurred, processed,
         evidence, venue_pin) = self._stage_restricted_sell_recovery()
        # Valid ledger-only CREATED order, no dispatch or additional fill.
        with self.owner() as tx:
            extra = tx.apply("ledger", self.ledger._create_locked, "c" * 64,
                             symbol="QQQ", side="SELL", qty=1,
                             limit_price=D(100), now=processed)
        self.assertEqual(extra.status, "CREATED")
        before = self.dump()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FILL_EVIDENCE_MISMATCH"):
            _post_genesis_sell_fixture(
                self.book, self.ledger, self.venue(), sell_id,
                **dict(evidence, now=processed, buy_order_id=buy_id,
                       buy_operation_id=buy_args["operation_id"],
                       buy_command_json=buy_args["command_json"]))
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.ledger.get(buy_id), buy_result)
        self.assertEqual(self.ledger.get(extra.client_order_id), extra)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(94999))
        self.assertEqual(self.venue().checkpoint_digest_fixture(), venue_pin)
