"""Disconnected composition fixture on current lineage, not runtime ownership.

Reuse the existing checked book/ledger operations. The explicit private
connection reassignment is a test fixture ONLY; no migration, venue or
dispatch authority is established.
"""
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora._financial_transaction import FinancialTransactionError
from alphora._financial_connection_policy import FinancialConnectionPolicyError
from alphora.orders import FillView, OrderLedger
from alphora._local_fill_evidence import (
    _read_lifecycle_full_fill_locked, _require_posted_full_fill_concordance_locked,
)
from alphora._local_full_buy import _paired_buy_state, _post_local_full_buy
from alphora.broker._local_venue_events import _install_local_venue_events, _money
from alphora.broker._local_venue_lifecycle import (
    LIFECYCLE_TABLES, _LocalVenueLifecycle, _install_local_venue_lifecycle,
)
from alphora.broker.base import FillEvent
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount


class CurrentBookLedgerCompositionTests(unittest.TestCase):
    def setUp(self):
        self._open_fixture()

    def _open_fixture(self, *, ack_delay=0):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "common.sqlite"
        self.session = "2026-11-02"
        self.now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        self.oid = "a" * 64
        self.book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(self.book.close)
        self.ledger = OrderLedger(self.path, session_id=self.session)
        # Seed only local synthetic records, before the shared owner.
        try:
            account = PaperAccount(D(100000), D(100000), D(100000),
                                   D(0), self.session)
            self.book.reserve_buy(self.oid, account,
                                  BuyProposal("SPY", D(100), D(50), D(48)),
                                  fee_budget=D(1), reconciled=True)
            self.ledger.create(self.oid, symbol="SPY", side="BUY", qty=100,
                               limit_price=D(50), stop_price=D(48), now=self.now)
            self.ledger.mark_sent(self.oid, now=self.now)
            self.ledger.mark_acked(self.oid, "paper-00000001",
                                   now=self.now + timedelta(seconds=ack_delay))
        finally:
            self.ledger.close()
        self.ledger._db = self.book._db

    def owner(self, venue=None):
        reads = {"book": self.book._transaction_rows,
                 "ledger": self.ledger._transaction_rows}
        tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                           "hypothetical_sells", "reconciliation_guard"),
                  "ledger": ("orders", "order_events", "order_fills", "ledger_meta")}
        if venue is not None:
            reads["venue"] = venue.snapshot
            tables["venue"] = ()
        return _scoped_financial_write(self.book._db, reads, tables)

    def rows(self):
        return tuple(self.book._db.iterdump())

    def post(self, tx, fill_id, qty, price, fee, seconds):
        stamp = self.now + timedelta(seconds=seconds)
        order = tx.apply("ledger", self.ledger._record_fill_locked,
                         self.oid, fill_id, qty, price, fee=fee,
                         occurred_at=stamp, now=stamp)
        book = tx.apply("book", self.book._record_checked_buy_fill_locked,
                        self.oid, fill_id, qty, price, fee=fee,
                        expected_order=("SPY", 100, D(50), D(48)))
        return order, book

    def test_partial_full_exact_replay_and_reopen(self):
        with self.owner() as tx:
            order, book = self.post(tx, "f1", 40, D(49), D("0.40"), 1)
            self.assertEqual((order.status, order.filled),
                             ("PARTIALLY_FILLED", 40))
            self.assertEqual(book.cash, D("98039.60"))
            self.assertEqual(book.reserved_cash, D("3000.60"))
        before = self.rows()
        with self.owner() as tx:
            self.assertEqual(self.post(tx, "f1", 40, D(49), D("0.40"), 1),
                             (order, book))
        self.assertEqual(self.rows(), before)
        with self.owner() as tx:
            order, book = self.post(tx, "f2", 60, D(50), D("0.60"), 2)
            self.assertEqual((order.status, order.filled), ("FILLED", 100))
            self.assertEqual(book.cash, D(95039))
            self.assertEqual(book.reserved_cash, D(0))
            self.assertEqual(book.positions, (("SPY", 100, D(4961)),))
        other_book = OfflineReservations(self.path, session_id=self.session)
        self.addCleanup(other_book.close)
        other_ledger = OrderLedger(self.path, session_id=self.session)
        self.addCleanup(other_ledger.close)
        self.assertEqual(other_book.snapshot(), book)
        self.assertEqual(other_ledger.get(self.oid), order)

    def test_book_failure_rolls_back_provisional_ledger_fill(self):
        before = self.rows()
        with self.assertRaises(ValueError):
            with self.owner() as tx:
                stamp = self.now + timedelta(seconds=1)
                order = tx.apply("ledger", self.ledger._record_fill_locked,
                                 self.oid, "f1", 40, D(49), fee=D("0.40"),
                                 occurred_at=stamp, now=stamp)
                self.assertEqual(order.filled, 40)
                # Deliberately inconsistent expected order: checked book
                # operation must reject without committing the ledger.
                tx.apply("book", self.book._record_checked_buy_fill_locked,
                         self.oid, "f1", 40, D(49), fee=D("0.40"),
                         expected_order=("SPY", 99, D(50), D(48)))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(100000))
        with self.owner() as tx:
            order, book = self.post(tx, "f1", 40, D(49), D("0.40"), 1)
        self.assertEqual(order.filled, 40)
        self.assertEqual(book.cash, D("98039.60"))

    def _paired_buy_state(self, receipt):
        return _paired_buy_state(self.book, self.ledger, self.oid,
                                 self.session, receipt)

    def _post_paired_buy_fixture(self, receipt, *, now, venue=None):
        """Typed, caller-asserted synthetic receipt; not venue authorization.

        Adapt the restricted paired-posting pattern from #159. No raw owner
        handle escapes and no successful result is returned before commit.
        """
        if venue is not None:
            return _post_local_full_buy(
                self.book, self.ledger, venue, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt, now=now)
        with self.owner() as tx:
            order, state, before = tx.check(self._paired_buy_state, receipt)
            result = tx.apply(
                "ledger", self.ledger._record_fill_locked,
                receipt.client_order_id, receipt.fill_id, receipt.qty,
                receipt.price, fee=receipt.fee,
                occurred_at=receipt.occurred_at, now=now)
            book = tx.apply(
                "book", self.book._record_checked_buy_fill_locked,
                receipt.client_order_id, receipt.fill_id, receipt.qty,
                receipt.price, fee=receipt.fee,
                expected_order=(order.symbol, order.qty, order.limit_price,
                                order.stop_price))
            actual, snapshot, after = tx.check(self._paired_buy_state, receipt)
            expected = dict(before)
            expected[receipt.fill_id] = (receipt.client_order_id, receipt.qty,
                                         receipt.price, receipt.fee)
            def verify():
                if (actual, snapshot, after) != (result, book, expected):
                    raise FinancialTransactionError("SYNTHETIC_BUY_PAIR_MISMATCH")
            tx.check(verify)
        return result, book

    def _receipt(self, ident="f1", qty=40, price=D(49), fee=D("0.40"), seconds=1):
        return FillView(ident, self.oid, qty, price, fee,
                        self.now + timedelta(seconds=seconds))

    def test_typed_pair_partial_full_and_historical_replay(self):
        first = self._receipt()
        second = self._receipt("f2", 60, D(50), D("0.60"), 2)
        order, state = self._post_paired_buy_fixture(first, now=first.occurred_at)
        self.assertEqual((order.filled, state.cash, state.reserved_cash),
                         (40, D("98039.60"), D("3000.60")))
        order, state = self._post_paired_buy_fixture(second, now=second.occurred_at)
        self.assertEqual((order.filled, state.cash, state.reserved_cash),
                         (100, D(95039), D(0)))
        before = self.rows()
        self.assertEqual(self._post_paired_buy_fixture(first, now=second.occurred_at),
                         (order, state))
        self.assertEqual(self.rows(), before)

    def test_typed_pair_refuses_omitted_successful_book_leg(self):
        receipt = self._receipt()
        before = self.rows()
        with patch.object(self.book, "_record_checked_buy_fill_locked",
                          return_value=self.book.snapshot()):
            with self.assertRaises(FinancialTransactionError):
                self._post_paired_buy_fixture(receipt, now=receipt.occurred_at)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).filled, 0)
        self.assertEqual(self.book.snapshot().cash, D(100000))

    def test_typed_pair_refuses_different_successful_book_receipt(self):
        receipt = self._receipt()
        before = self.rows()
        original = self.book._record_checked_buy_fill_locked
        def different(*args, **kwargs):
            return original(args[0], "different-fill", *args[2:], **kwargs)
        with patch.object(self.book, "_record_checked_buy_fill_locked",
                          side_effect=different):
            with self.assertRaises(FinancialTransactionError):
                self._post_paired_buy_fixture(receipt, now=receipt.occurred_at)
        self.assertEqual(self.rows(), before)

    def test_generic_owner_caught_book_failure_still_rolls_back(self):
        receipt = self._receipt()
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.owner() as tx:
                tx.apply("ledger", self.ledger._record_fill_locked,
                         self.oid, receipt.fill_id, receipt.qty, receipt.price,
                         fee=receipt.fee, occurred_at=receipt.occurred_at,
                         now=receipt.occurred_at)
                try:
                    tx.apply("book", self.book._record_checked_buy_fill_locked,
                             self.oid, receipt.fill_id, receipt.qty, receipt.price,
                             fee=receipt.fee,
                             expected_order=("SPY", 99, D(50), D(48)))
                except ValueError:
                    pass
        self.assertEqual(self.rows(), before)

    def test_typed_pair_refuses_preexisting_ledger_only_divergence(self):
        receipt = self._receipt()
        # Characterize the generic owner seam, not an installed manager path.
        with self.owner() as tx:
            tx.apply("ledger", self.ledger._record_fill_locked,
                     self.oid, receipt.fill_id, receipt.qty, receipt.price,
                     fee=receipt.fee, occurred_at=receipt.occurred_at,
                     now=receipt.occurred_at)
        self.assertEqual(self.ledger.get(self.oid).filled, 40)
        self.assertEqual(self.book.snapshot().cash, D(100000))
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(receipt, now=receipt.occurred_at)
        self.assertEqual(self.rows(), before)

    def _seed_durable_venue(self, *, acceptance_delay=0):
        db = self.book._db
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            _install_local_venue_events(db)
            _install_local_venue_lifecycle(db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        venue = _LocalVenueLifecycle(db)
        accepted_at = self.now + timedelta(seconds=acceptance_delay)
        stamp = accepted_at + timedelta(seconds=1)
        with _scoped_financial_write(db, {"venue": venue.snapshot},
                                     {"venue": LIFECYCLE_TABLES}) as tx:
            binding = tx.apply(
                "venue", venue.accept, event_id="accept-a",
                client_order_id=self.oid, session_id=self.session,
                policy_revision="r1", symbol="SPY", side="BUY",
                quantity=100, limit_price=D(50), at=accepted_at)
            fill = FillEvent("venue-fill", binding.broker_order_id,
                             self.oid, "SPY", "BUY", 100,
                             D(49), D(1), stamp)
            tx.apply("venue", venue.terminate, binding,
                     event_id="terminal-a", kind="FILLED", at=stamp, fill=fill)
        return venue, FillView("venue-fill", self.oid, 100, D(49), D(1), stamp)

    def test_durable_venue_full_buy_pair_and_exact_replay(self):
        venue, receipt = self._seed_durable_venue()
        evidence = venue.snapshot()
        order, state = self._post_paired_buy_fixture(
            receipt, now=receipt.occurred_at, venue=venue)
        self.assertEqual((order.status, order.filled, state.cash, state.reserved_cash),
                         ("FILLED", 100, D(95099), D(0)))
        self.assertEqual(state.positions, (("SPY", 100, D(4901)),))
        self.assertEqual(venue.snapshot(), evidence)
        before = self.rows()
        self.assertEqual(self._post_paired_buy_fixture(
            receipt, now=receipt.occurred_at, venue=venue), (order, state))
        self.assertEqual(self.rows(), before)

    def _install_real_cursor_fixture(self):
        from alphora._local_settlement_cursor import _install_local_settlement_cursor
        # Venue schema exists before the cursor genesis; no venue evidence yet.
        db = self.book._db
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            _install_local_venue_events(db)
            _install_local_venue_lifecycle(db)
            _install_local_settlement_cursor(db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def test_cursor_bound_buy_and_sell_commit_and_refuse_blind_retry(self):
        from alphora._local_settlement_cursor import (
            _SettlementCursor, _post_cursor_bound_full_fill,
        )
        self._install_real_cursor_fixture()
        # Existing venue fixture installs schema; skip only that setup here.
        def post_buy(receipt, *, now, venue):
            return _post_cursor_bound_full_fill(
                self.book, self.ledger, venue, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt, now=now)
        with patch(__name__ + "._install_local_venue_events"), patch(
                __name__ + "._install_local_venue_lifecycle"), patch.object(
                    self, "_post_paired_buy_fixture", side_effect=post_buy):
            venue, sell_id, args = self._stage_current_full_sell()
        db = self.book._db
        cursor = _SettlementCursor(db)
        self.assertEqual([(r[0], r[2]) for r in cursor.snapshot()],
                         [(2, "venue-fill")])
        before = self.rows()
        original = _SettlementCursor._append_locked
        def fail_after_append(instance, row):
            original(instance, row)
            raise RuntimeError("CURSOR_WRITE_FAILED")
        with patch.object(_SettlementCursor, "_append_locked", fail_after_append):
            with self.assertRaisesRegex(RuntimeError, "CURSOR_WRITE_FAILED"):
                _post_cursor_bound_full_fill(self.book, self.ledger, venue,
                                             sell_id, **args)
        self.assertEqual(self.rows(), before)
        result, state = _post_cursor_bound_full_fill(
            self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual((result.status, state.cash), ("FILLED", D(100598)))
        self.assertEqual([(r[0], r[2]) for r in cursor.snapshot()],
                         [(2, "venue-fill"), (4, "venue-sell")])
        committed = self.rows()
        with self.assertRaises(FinancialTransactionError):
            _post_cursor_bound_full_fill(self.book, self.ledger, venue,
                                         sell_id, **args)
        self.assertEqual(self.rows(), committed)
        other = sqlite3.connect(self.path)
        try:
            self.assertEqual(_SettlementCursor(other).snapshot(), cursor.snapshot())
            self.assertEqual(tuple(other.iterdump()), committed)
        finally:
            other.close()

    def test_real_cursor_composes_under_owner_and_rejects_wrong_registration(self):
        from alphora._local_settlement_cursor import (
            _SettlementCursor, _cursor_settlement_scope,
            _apply_cursor_bound_full_fill_locked, _post_cursor_bound_full_fill,
        )
        from alphora._financial_connection_policy import verify_financial_connection
        self._install_real_cursor_fixture()

        def post_buy(receipt, *, now, venue):
            return _post_cursor_bound_full_fill(
                self.book, self.ledger, venue, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt, now=now)

        with patch(__name__ + "._install_local_venue_events"), patch(
                __name__ + "._install_local_venue_lifecycle"), patch.object(
                    self, "_post_paired_buy_fixture", side_effect=post_buy):
            venue, sell_id, args = self._stage_current_full_sell()
        db = self.book._db
        cursor = _SettlementCursor(db)
        verify_financial_connection(db)
        before = self.rows()
        evidence = venue.snapshot()

        def post(tx):
            return _apply_cursor_bound_full_fill_locked(
                tx, self.book, self.ledger, venue, cursor, sell_id, **args)

        for defect in ("missing", "wrong_instance", "tables"):
            with self.subTest(defect=defect):
                reads, tables = _cursor_settlement_scope(
                    self.book, self.ledger, venue, cursor)
                if defect == "missing":
                    del reads["cursor"]
                    del tables["cursor"]
                elif defect == "wrong_instance":
                    reads["cursor"] = _SettlementCursor(db).snapshot
                else:
                    tables["cursor"] += ("test_extra_table",)
                with self.assertRaises(FinancialTransactionError):
                    with _scoped_financial_write(db, reads, tables) as tx:
                        with self.assertRaises(FinancialTransactionError):
                            post(tx)
                self.assertEqual(self.rows(), before)

        reads, tables = _cursor_settlement_scope(
            self.book, self.ledger, venue, cursor)

        def fail():
            raise RuntimeError("AFTER_REAL_CURSOR")

        with self.assertRaises(FinancialTransactionError):
            with _scoped_financial_write(db, reads, tables) as tx:
                result, state = post(tx)
                self.assertEqual((result.status, state.cash), ("FILLED", D(100598)))
                self.assertEqual(len(cursor.snapshot()), 2)
                with self.assertRaisesRegex(RuntimeError, "AFTER_REAL_CURSOR"):
                    tx.check(fail)
        self.assertEqual(self.rows(), before)
        self.assertEqual(venue.snapshot(), evidence)

        # A later permitted write refreshes the cursor component snapshot.
        # Final cross-component verification must still refuse commitment.
        for statement in (
                "DELETE FROM local_settlement_cursor_v1 WHERE sequence=4",
                "UPDATE local_settlement_cursor_v1 SET policy_revision='r2' WHERE sequence=4"):
            with self.subTest(statement=statement):
                with self.assertRaises(FinancialTransactionError):
                    with _scoped_financial_write(db, reads, tables) as tx:
                        post(tx)
                        tx.apply("cursor", db.execute, statement)
                self.assertEqual(self.rows(), before)
                self.assertEqual(venue.snapshot(), evidence)
                other = sqlite3.connect(self.path)
                try:
                    self.assertEqual(tuple(other.iterdump()), before)
                finally:
                    other.close()

        with _scoped_financial_write(db, reads, tables) as tx:
            result, state = post(tx)
            self.assertEqual((result.status, state.cash), ("FILLED", D(100598)))
            other = sqlite3.connect(self.path)
            try:
                self.assertEqual(tuple(other.iterdump()), before)
            finally:
                other.close()
        self.assertEqual(self.book.snapshot().cash, D(100598))
        self.assertEqual([(r[0], r[2]) for r in cursor.snapshot()],
                         [(2, "venue-fill"), (4, "venue-sell")])
        self.assertEqual(venue.snapshot(), evidence)

    def test_cursor_final_check_binds_filled_buy_identity(self):
        from alphora._local_settlement_cursor import (
            _SettlementCursor, _cursor_settlement_scope,
            _apply_cursor_bound_full_fill_locked,
        )
        from alphora._financial_connection_policy import verify_financial_connection
        self._install_real_cursor_fixture()
        with patch(__name__ + "._install_local_venue_events"), patch(
                __name__ + "._install_local_venue_lifecycle"):
            venue, receipt = self._seed_durable_venue()
        db = self.book._db
        cursor = _SettlementCursor(db)
        verify_financial_connection(db)
        reads, tables = _cursor_settlement_scope(
            self.book, self.ledger, venue, cursor)
        before, evidence = self.rows(), venue.snapshot()

        def post(tx):
            return _apply_cursor_bound_full_fill_locked(
                tx, self.book, self.ledger, venue, cursor, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt,
                now=receipt.occurred_at)

        # Each changed term remains individually valid and preserves the fill
        # receipt, cursor and cash; the final identity join must reject it.
        for field, value in (("symbol", "QQQ"), ("limit_price", "51"),
                             ("stop_price", "47")):
            with self.subTest(field=field):
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
                    with _scoped_financial_write(db, reads, tables) as tx:
                        post(tx)
                        posted_cursor = cursor.snapshot()
                        tx.apply("book", db.execute,
                                 f"UPDATE buy_intents SET {field}=? WHERE id=?",
                                 (value, self.oid))
                        self.assertEqual(self.book._snapshot().cash, D(95099))
                        self.assertEqual(cursor.snapshot(), posted_cursor)
                self.assertEqual(self.rows(), before)
                self.assertEqual(venue.snapshot(), evidence)
                other = sqlite3.connect(self.path)
                try:
                    self.assertEqual(tuple(other.iterdump()), before)
                finally:
                    other.close()

        with _scoped_financial_write(db, reads, tables) as tx:
            order, state = post(tx)
            self.assertEqual((order.status, state.cash, state.positions),
                             ("FILLED", D(95099), (("SPY", 100, D(4901)),)))
        self.assertEqual(self.book.snapshot().positions, (("SPY", 100, D(4901)),))
        self.assertEqual(len(cursor.snapshot()), 1)

    def _assert_later_component_rolls_back_pair(self, venue, post, expected_cash):
        """Test-only cursor: no production schema or execution authority."""
        from alphora._financial_connection_policy import verify_financial_connection
        db = self.book._db
        db.execute("CREATE TABLE test_execution_cursor (id INTEGER PRIMARY KEY, seq INTEGER)")
        db.execute("INSERT INTO test_execution_cursor VALUES (1,0)")
        verify_financial_connection(db)
        reads = {"book": self.book._transaction_rows,
                 "ledger": self.ledger._transaction_rows,
                 "venue": venue.snapshot,
                 "cursor": lambda: tuple(db.execute(
                     "SELECT id,seq FROM test_execution_cursor ORDER BY id"))}
        tables = {"book": ("book_meta", "buy_intents", "hypothetical_fills",
                           "hypothetical_sells", "reconciliation_guard"),
                  "ledger": ("orders", "order_events", "order_fills", "ledger_meta"),
                  "venue": (), "cursor": ("test_execution_cursor",)}
        before = self.rows()
        evidence = venue.snapshot()

        def fail():
            raise RuntimeError("AFTER_CURSOR")

        # A failure after both accounting legs and cursor write must roll
        # all provisional state back, preserving the incurred venue receipt.
        with self.assertRaisesRegex(RuntimeError, "AFTER_CURSOR"):
            with _scoped_financial_write(db, reads, tables) as tx:
                post(tx)
                tx.apply("cursor", db.execute,
                         "UPDATE test_execution_cursor SET seq=1 WHERE id=1")
                tx.check(fail)
        self.assertEqual(self.rows(), before)
        self.assertEqual(venue.snapshot(), evidence)

        # A successful outer commit publishes both legs and the cursor.
        with _scoped_financial_write(db, reads, tables) as tx:
            result, state = post(tx)
            self.assertEqual(result.status, "FILLED")
            self.assertEqual(state.cash, expected_cash)
            tx.apply("cursor", db.execute,
                     "UPDATE test_execution_cursor SET seq=1 WHERE id=1")
        self.assertEqual(self.book.snapshot().cash, expected_cash)
        self.assertEqual(reads["cursor"](), ((1, 1),))
        self.assertEqual(venue.snapshot(), evidence)

    def test_durable_full_buy_composes_with_later_owner_component(self):
        from alphora._local_full_buy import _apply_local_full_buy_locked
        venue, receipt = self._seed_durable_venue()
        self._assert_later_component_rolls_back_pair(
            venue, lambda tx: _apply_local_full_buy_locked(
                tx, self.book, self.ledger, venue, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt,
                now=receipt.occurred_at), D(95099))

    def test_durable_full_sell_composes_with_later_owner_component(self):
        from alphora._local_full_sell import _apply_local_full_sell_locked
        venue, sell_id, args = self._stage_current_full_sell()
        self._assert_later_component_rolls_back_pair(
            venue, lambda tx: _apply_local_full_sell_locked(
                tx, self.book, self.ledger, venue, sell_id, **args), D(100598))

    def _assert_rejected_owner_preserves_store(self, venue, post):
        from alphora._local_full_buy import _local_settlement_scope
        db = self.book._db
        before = self.rows()
        for defect in ("missing", "reader", "wrong_instance", "tables"):
            with self.subTest(defect=defect):
                reads, tables = _local_settlement_scope(self.book, self.ledger, venue)
                if defect == "missing":
                    del reads["venue"]
                    del tables["venue"]
                elif defect == "reader":
                    reads["venue"] = lambda: ()
                elif defect == "wrong_instance":
                    reads["venue"] = _LocalVenueLifecycle(db).snapshot
                else:
                    tables["book"] += ("local_venue_lifecycle_v1",)
                # Catch the helper rejection inside the owner. The poisoned
                # owner must still refuse its eventual commit.
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "FINANCIAL_TRANSACTION_UNUSABLE"):
                    with _scoped_financial_write(db, reads, tables) as tx:
                        with self.assertRaises(FinancialTransactionError):
                            post(tx)
                self.assertEqual(self.rows(), before)
                other = sqlite3.connect(self.path)
                try:
                    self.assertEqual(tuple(other.iterdump()), before)
                finally:
                    other.close()

        # The genuine owner must also refuse later mutation of its read-only
        # venue evidence, and roll back already provisional accounting.
        reads, tables = _local_settlement_scope(self.book, self.ledger, venue)
        with self.assertRaises(FinancialTransactionError):
            with _scoped_financial_write(db, reads, tables) as tx:
                post(tx)
                with self.assertRaises(FinancialTransactionError):
                    tx.apply("venue", db.execute,
                             "UPDATE local_venue_lifecycle_v1 SET sequence=999")
        self.assertEqual(self.rows(), before)
        other = sqlite3.connect(self.path)
        try:
            self.assertEqual(tuple(other.iterdump()), before)
        finally:
            other.close()

    def test_durable_full_buy_refuses_noncanonical_owner(self):
        from alphora._local_full_buy import _apply_local_full_buy_locked
        venue, receipt = self._seed_durable_venue()
        self._assert_rejected_owner_preserves_store(
            venue, lambda tx: _apply_local_full_buy_locked(
                tx, self.book, self.ledger, venue, self.oid,
                terminal_event_id="terminal-a", expected_session=self.session,
                expected_policy_revision="r1", expected_receipt=receipt,
                now=receipt.occurred_at))

    def test_durable_full_sell_refuses_noncanonical_owner(self):
        from alphora._local_full_sell import _apply_local_full_sell_locked
        venue, sell_id, args = self._stage_current_full_sell()
        self._assert_rejected_owner_preserves_store(
            venue, lambda tx: _apply_local_full_sell_locked(
                tx, self.book, self.ledger, venue, sell_id, **args))

    def test_durable_buy_rejects_discontinuous_venue_sequence(self):
        venue, receipt = self._seed_durable_venue()
        db = self.book._db
        # The receipt, digest, order identity and timestamps are unchanged.
        # Only the global sequence has a missing event at position 2.
        db.execute("UPDATE local_venue_lifecycle_v1 SET sequence=3 "
                   "WHERE event_id='terminal-a'")
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            self._post_paired_buy_fixture(receipt, now=receipt.occurred_at,
                                          venue=venue)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(100000))
        # Test fixture restores the original sequence; runtime must never
        # repair or renumber historical evidence automatically.
        db.execute("UPDATE local_venue_lifecycle_v1 SET sequence=2 "
                   "WHERE event_id='terminal-a'")
        order, state = self._post_paired_buy_fixture(
            receipt, now=receipt.occurred_at, venue=venue)
        self.assertEqual((order.status, state.cash), ("FILLED", D(95099)))

    def test_durable_sell_rejects_discontinuous_venue_sequence(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()
        db = self.book._db
        db.execute("UPDATE local_venue_lifecycle_v1 SET sequence=5 "
                   "WHERE event_id='terminal-b'")
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            _post_local_full_sell(self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(95099))
        db.execute("UPDATE local_venue_lifecycle_v1 SET sequence=4 "
                   "WHERE event_id='terminal-b'")
        order, state = _post_local_full_sell(
            self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual((order.status, state.cash), ("FILLED", D(100598)))

    def test_durable_venue_refuses_forged_caller_price(self):
        venue, receipt = self._seed_durable_venue()
        forged = FillView(receipt.fill_id, self.oid, 100,
                          D(48), D(1), receipt.occurred_at)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(forged, now=forged.occurred_at,
                                          venue=venue)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).filled, 0)
        self.assertEqual(self.book.snapshot().cash, D(100000))

    def test_durable_venue_refuses_conflicting_policy_pin(self):
        venue, receipt = self._seed_durable_venue()
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            with self.owner(venue) as tx:
                tx.check(_read_lifecycle_full_fill_locked, self.book._db,
                         self.ledger, venue, self.oid,
                         terminal_event_id="terminal-a",
                         expected_session=self.session,
                         expected_policy_revision="different")
        self.assertEqual(self.rows(), before)

    def test_durable_venue_refuses_changed_persisted_price_or_fee_before_posting(self):
        venue, receipt = self._seed_durable_venue()
        db = self.book._db
        for column, value in (("price", D(48)), ("fee", D(0))):
            with self.subTest(column=column):
                original = db.execute("SELECT " + column + " FROM local_venue_fill_v1").fetchone()[0]
                db.execute("UPDATE local_venue_fill_v1 SET " + column + "=?",
                           (_money(value, positive=column == "price"),))
                forged = FillView(receipt.fill_id, self.oid, 100,
                                  value if column == "price" else receipt.price,
                                  value if column == "fee" else receipt.fee,
                                  receipt.occurred_at)
                before = self.rows()
                try:
                    with self.assertRaises(FinancialTransactionError):
                        self._post_paired_buy_fixture(forged, now=forged.occurred_at,
                                                      venue=venue)
                    self.assertEqual(self.rows(), before)
                    self.assertEqual(self.ledger.get(self.oid).filled, 0)
                    self.assertEqual(self.book.snapshot().cash, D(100000))
                finally:
                    db.execute("UPDATE local_venue_fill_v1 SET " + column + "=?", (original,))
        order, state = self._post_paired_buy_fixture(receipt, now=receipt.occurred_at,
                                                      venue=venue)
        self.assertEqual((order.filled, state.cash), (100, D(95099)))
        db.execute("UPDATE local_venue_fill_v1 SET price=?", (_money(D(48), positive=True),))
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(receipt, now=receipt.occurred_at, venue=venue)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.book.snapshot().cash, D(95099))

    def test_durable_typed_buy_requires_venue_and_rolls_back_missing_book_leg(self):
        venue, receipt = self._seed_durable_venue()
        kwargs = dict(terminal_event_id="terminal-a", expected_session=self.session,
                      expected_policy_revision="r1", expected_receipt=receipt,
                      now=receipt.occurred_at)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            _post_local_full_buy(self.book, self.ledger, None, self.oid, **kwargs)
        self.assertEqual(self.rows(), before)
        with patch.object(self.book, "_record_checked_buy_fill_locked",
                          return_value=self.book.snapshot()):
            with self.assertRaises(FinancialTransactionError):
                _post_local_full_buy(self.book, self.ledger, venue, self.oid, **kwargs)
        self.assertEqual(self.rows(), before)
        order, state = _post_local_full_buy(
            self.book, self.ledger, venue, self.oid, **kwargs)
        self.assertEqual((order.filled, state.cash), (100, D(95099)))

    def test_durable_buy_rejects_posting_before_execution(self):
        venue, receipt = self._seed_durable_venue()
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(
                receipt, now=receipt.occurred_at - timedelta(microseconds=1),
                venue=venue)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(100000))
        order, state = self._post_paired_buy_fixture(
            receipt, now=receipt.occurred_at, venue=venue)
        self.assertEqual((order.updated_at, state.cash),
                         (receipt.occurred_at, D(95099)))

    def test_durable_buy_late_ack_requires_causal_posting_time(self):
        self._open_fixture(ack_delay=3)
        venue, receipt = self._seed_durable_venue()
        ack_at = self.now + timedelta(seconds=3)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(
                receipt, now=ack_at - timedelta(microseconds=1), venue=venue)
        self.assertEqual(self.rows(), before)
        order, state = self._post_paired_buy_fixture(
            receipt, now=ack_at, venue=venue)
        self.assertEqual((order.updated_at, state.cash), (ack_at, D(95099)))
        self.assertEqual(self.book._db.execute(
            "SELECT occurred_at FROM order_fills WHERE fill_id=?",
            (receipt.fill_id,)).fetchone()[0], receipt.occurred_at.isoformat())

    def test_durable_buy_replay_rejects_backwards_observation_without_rewriting(self):
        venue, receipt = self._seed_durable_venue()
        posted_at = receipt.occurred_at + timedelta(seconds=4)
        result = self._post_paired_buy_fixture(
            receipt, now=posted_at, venue=venue)
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._post_paired_buy_fixture(
                receipt, now=posted_at - timedelta(microseconds=1), venue=venue)
        self.assertEqual(self.rows(), before)
        for now in (posted_at, posted_at + timedelta(seconds=10)):
            with self.subTest(now=now):
                self.assertEqual(self._post_paired_buy_fixture(
                    receipt, now=now, venue=venue), result)
                self.assertEqual(self.rows(), before)
        self.assertEqual(result[0].updated_at, posted_at)

    def test_durable_buy_refuses_ack_before_venue_acceptance(self):
        venue, receipt = self._seed_durable_venue(acceptance_delay=1)
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            self._post_paired_buy_fixture(
                receipt, now=receipt.occurred_at, venue=venue)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(self.oid).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(100000))

    def _stage_current_full_sell(self, *, early_ack=False):
        venue, buy = self._seed_durable_venue()
        self._post_paired_buy_fixture(buy, now=buy.occurred_at, venue=venue)
        sell_id = "b" * 64
        created = self.now + timedelta(seconds=2)
        accepted = created + timedelta(seconds=1)
        occurred = accepted + timedelta(seconds=1)
        posted = occurred + timedelta(seconds=1)
        self.ledger.create(sell_id, symbol="SPY", side="SELL", qty=100,
                           limit_price=D(54), now=created)
        self.ledger.mark_sent(sell_id, now=created)
        with _scoped_financial_write(
                self.book._db, {"venue": venue.snapshot},
                {"venue": LIFECYCLE_TABLES}) as tx:
            binding = tx.apply(
                "venue", venue.accept, event_id="accept-b",
                client_order_id=sell_id, session_id=self.session,
                policy_revision="r1", symbol="SPY", side="SELL",
                quantity=100, limit_price=D(54), at=accepted)
            fill = FillEvent("venue-sell", binding.broker_order_id,
                             sell_id, "SPY", "SELL", 100,
                             D(55), D(1), occurred)
            tx.apply("venue", venue.terminate, binding,
                     event_id="terminal-b", kind="FILLED", at=occurred, fill=fill)
        self.ledger.mark_acked(sell_id, binding.broker_order_id,
                               now=created if early_ack else posted)
        receipt = FillView("venue-sell", sell_id, 100, D(55), D(1), occurred)
        args = dict(terminal_event_id="terminal-b", expected_session=self.session,
                    expected_policy_revision="r1", expected_receipt=receipt,
                    now=posted, buy_order_id=self.oid,
                    buy_terminal_event_id="terminal-a", expected_buy_receipt=buy)
        return venue, sell_id, args


    def _check_posted_concordance(self, venue):
        db = self.book._db
        db.execute("BEGIN")
        try:
            _require_posted_full_fill_concordance_locked(
                db, self.ledger, venue, expected_session=self.session,
                expected_policy_revision="r1")
        finally:
            db.execute("ROLLBACK")

    def test_posted_concordance_refuses_unposted_full_buy(self):
        venue, receipt = self._seed_durable_venue()
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._check_posted_concordance(venue)
        self.assertEqual(self.rows(), before)
        self._post_paired_buy_fixture(receipt, now=receipt.occurred_at, venue=venue)
        before = self.rows()
        self.assertIsNone(self._check_posted_concordance(venue))
        self.assertEqual(self.rows(), before)

    def test_posted_concordance_refuses_terminal_ledger_only_sell(self):
        venue, sell_id, args = self._stage_current_full_sell()
        receipt = args["expected_receipt"]
        self.ledger.record_fill(
            sell_id, receipt.fill_id, receipt.qty, receipt.price,
            fee=receipt.fee, occurred_at=receipt.occurred_at, now=args["now"])
        before = self.rows()
        self.assertEqual(self.ledger.get(sell_id).status, "FILLED")
        self.assertEqual(self.book.snapshot().cash, D(95099))
        with self.assertRaises(FinancialTransactionError):
            self._check_posted_concordance(venue)
        self.assertEqual(self.rows(), before)

    def test_posted_concordance_refuses_wrong_book_receipt_identity(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()
        _post_local_full_sell(self.book, self.ledger, venue, sell_id, **args)
        before = self.rows()
        self.assertIsNone(self._check_posted_concordance(venue))
        self.assertEqual(self.rows(), before)
        # Synthetic database fault: aggregate cash and holdings still agree,
        # but the receipt identity no longer matches the venue and ledger.
        self.book._db.execute(
            "UPDATE hypothetical_sells SET id='wrong-id' WHERE id=?",
            (args["expected_receipt"].fill_id,))
        self.assertEqual(self.book.snapshot().cash, D(100598))
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            self._check_posted_concordance(venue)
        self.assertEqual(self.rows(), before)

    def test_durable_sell_refuses_ack_before_venue_acceptance(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell(early_ack=True)
        before = self.rows()
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            _post_local_full_sell(self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(95099))

    def test_current_full_sell_pair_and_read_only_replay(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()
        evidence = venue.snapshot()
        result, state = _post_local_full_sell(self.book, self.ledger, venue,
                                             sell_id, **args)
        self.assertEqual((result.status, result.filled), ("FILLED", 100))
        self.assertEqual((state.cash, state.realized_pnl, state.positions,
                          state.reserved_cash), (D(100598), D(598), (), D(0)))
        self.assertEqual(venue.snapshot(), evidence)
        before = self.rows()
        self.assertEqual(_post_local_full_sell(
            self.book, self.ledger, venue, sell_id,
            **dict(args, now=args["now"] + timedelta(seconds=1))), (result, state))
        self.assertEqual(self.rows(), before)
        with self.assertRaises(FinancialTransactionError):
            _post_local_full_sell(self.book, self.ledger, venue, sell_id,
                                  **dict(args, now=args["now"] - timedelta(microseconds=1)))
        self.assertEqual(self.rows(), before)

    def test_current_full_sell_refuses_forged_evidence_and_missing_leg(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()
        before = self.rows()
        receipt = args["expected_receipt"]
        forged = FillView(receipt.fill_id, sell_id, 100, D(56), D(1),
                          receipt.occurred_at)
        with self.assertRaises(FinancialTransactionError):
            _post_local_full_sell(self.book, self.ledger, venue, sell_id,
                                  **dict(args, expected_receipt=forged))
        self.assertEqual(self.rows(), before)
        with patch.object(self.book, "_record_checked_sell_fill_locked",
                          side_effect=lambda *a, **k: self.book._snapshot()):
            with self.assertRaises(FinancialTransactionError):
                _post_local_full_sell(self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(95099))

    def test_current_full_sell_unposted_halt_preserves_venue_evidence(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()
        self.book.halt()
        before = self.rows()
        with self.assertRaises(FinancialTransactionError):
            _post_local_full_sell(self.book, self.ledger, venue, sell_id, **args)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.ledger.get(sell_id).status, "ACKED")
        self.assertEqual(self.book.snapshot().cash, D(95099))

    def _assert_unsafe_posting_rejected(self, post):
        db = self.book._db
        for name, unsafe, safe in (("foreign_keys", 0, 1),
                                   ("recursive_triggers", 0, 1),
                                   ("ignore_check_constraints", 1, 0),
                                   ("main.synchronous", 1, 2)):
            with self.subTest(pragma=name):
                before = self.rows()
                db.execute(f"PRAGMA {name}={unsafe}")
                try:
                    with self.assertRaisesRegex(FinancialConnectionPolicyError,
                                                "UNSAFE:" + name):
                        post()
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(db.execute(f"PRAGMA {name}").fetchone(),
                                     (unsafe,))
                    self.assertEqual(self.rows(), before)
                finally:
                    db.execute(f"PRAGMA {name}={safe}")

    def test_durable_buy_requires_safe_connection_for_post_and_replay(self):
        venue, receipt = self._seed_durable_venue()

        def post():
            return self._post_paired_buy_fixture(
                receipt, now=receipt.occurred_at, venue=venue)

        self._assert_unsafe_posting_rejected(post)
        self.assertEqual(self.book.snapshot().cash, D(100000))
        result = post()
        self.assertEqual((result[0].filled, result[1].cash), (100, D(95099)))
        self._assert_unsafe_posting_rejected(post)
        self.assertEqual(post(), result)

    def test_durable_sell_requires_safe_connection_for_post_and_replay(self):
        from alphora._local_full_sell import _post_local_full_sell
        venue, sell_id, args = self._stage_current_full_sell()

        def post():
            return _post_local_full_sell(self.book, self.ledger, venue,
                                         sell_id, **args)

        self._assert_unsafe_posting_rejected(post)
        self.assertEqual(self.book.snapshot().cash, D(95099))
        result = post()
        self.assertEqual((result[0].filled, result[1].cash,
                          result[1].realized_pnl), (100, D(100598), D(598)))
        self._assert_unsafe_posting_rejected(post)
        self.assertEqual(post(), result)
