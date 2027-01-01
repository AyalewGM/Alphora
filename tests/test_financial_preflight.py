"""Preflight actual initialized financial components, no order admission."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import hashlib
import json
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_transaction import FinancialTransactionError
from alphora._financial_connection_policy import FinancialConnectionPolicyError
from alphora.broker._local_venue_lifecycle import _LocalVenueLifecycle
from alphora.broker.base import FillEvent
from alphora.orders import OrderLedger
from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora._financial_preflight import (
    _catalog, _preflight_existing_financial_store, _reference_financial_catalog,
    _require_financial_snapshot_locked, _verified_settled_financial_write,
)
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_config import _LocalVenueConfig

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D("100000"), D(0), D(1))


class FinancialPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def create(self, name):
        path = self.directory / name
        _create_financial_store(path, session_id=SESSION, venue_config=CONFIG)
        return path

    def check(self, path, **kwargs):
        return _preflight_existing_financial_store(
            path, session_id=kwargs.get("session_id", SESSION),
            venue_config=kwargs.get("venue_config", CONFIG),
            settled_policy_revision=kwargs.get("settled_policy_revision"))

    def dump(self, path):
        with closing(sqlite3.connect(path)) as db:
            return tuple(db.iterdump())

    def mutate(self, path, sql):
        with closing(sqlite3.connect(path)) as db:
            db.execute(sql)
            db.commit()

    def test_locked_preflight_uses_same_write_snapshot(self):
        path = self.create("locked.db")
        expected = _reference_financial_catalog(
            session_id=SESSION, venue_config=CONFIG)
        self.assertIsNone(self.check(path, settled_policy_revision="r1"))
        before = self.dump(path)
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            with self.assertRaisesRegex(ValueError, "FINANCIAL_PREFLIGHT_TRANSACTION_REQUIRED"):
                _require_financial_snapshot_locked(
                    db, expected, session_id=SESSION, venue_config=CONFIG)
            with _scoped_financial_write(
                    db, {"catalog": lambda: _catalog(db)}, {"catalog": ()}) as tx:
                self.assertIsNone(tx.check(
                    _require_financial_snapshot_locked, db, expected,
                    session_id=SESSION, venue_config=CONFIG,
                    settled_policy_revision="r1"))
                with closing(sqlite3.connect(path, timeout=0,
                                             isolation_level=None)) as other:
                    with self.assertRaises(sqlite3.OperationalError):
                        other.execute("UPDATE book_meta SET value='1' WHERE key='halted'")
            self.assertFalse(db.in_transaction)
        self.assertEqual(self.dump(path), before)
        # A prior cold PASS is not authority after a competing writer changes
        # the store; the same-owner check must observe the new evidence.
        self.mutate(path, "UPDATE local_venue_config_v1 SET venue_id='changed'")
        changed = self.dump(path)
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            with self.assertRaisesRegex(ValueError, "LOCAL_VENUE_CONFIG_UNVERIFIED"):
                with _scoped_financial_write(
                        db, {"catalog": lambda: _catalog(db)}, {"catalog": ()}) as tx:
                    tx.check(_require_financial_snapshot_locked, db, expected,
                             session_id=SESSION, venue_config=CONFIG,
                             settled_policy_revision="r1")
            self.assertFalse(db.in_transaction)
        self.assertEqual(self.dump(path), changed)

    def test_locked_preflight_pragmas_do_not_authorize_setters(self):
        path = self.create("pragma.db")
        before = self.dump(path)
        for sql in ("PRAGMA main.application_id=23",
                    "PRAGMA main.integrity_check(1)",
                    "PRAGMA main.foreign_key_check(book_meta)",
                    "PRAGMA temp.application_id"):
            with self.subTest(sql=sql):
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    with self.assertRaises(FinancialTransactionError):
                        with _scoped_financial_write(
                                db, {"catalog": lambda: _catalog(db)}, {"catalog": ()}) as tx:
                            tx.check(lambda: db.execute(sql).fetchall())
                    self.assertFalse(db.in_transaction)
        self.assertEqual(self.dump(path), before)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA main.application_id").fetchone(), (0,))

    def test_complete_store_and_existing_halt_not_modified(self):
        path = self.create("good.db")
        self.mutate(path, "UPDATE book_meta SET value='1' WHERE key='halted'")
        self.mutate(path, "UPDATE reconciliation_guard SET state='FATAL'")
        before = self.dump(path)
        self.assertIsNone(self.check(path))
        self.assertEqual(self.dump(path), before)

    def test_missing_or_extra_schema_is_rejected_without_repair(self):
        for i, sql in enumerate((
            "DROP TABLE order_fills",
            "DROP TABLE local_venue_config_v1",
            "CREATE TABLE extra(value TEXT)",
            "CREATE INDEX extra_index ON book_meta(value)",
            "CREATE VIEW extra_view AS SELECT * FROM book_meta",
            "CREATE TRIGGER extra_trigger AFTER UPDATE ON book_meta BEGIN SELECT 1; END",
            "PRAGMA user_version=0",
        )):
            with self.subTest(sql=sql):
                path = self.create(f"schema-{i}.db")
                self.mutate(path, sql)
                before = self.dump(path)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                    self.check(path)
                self.assertEqual(self.dump(path), before)

    def test_missing_file_and_partial_store_never_recreated(self):
        path = self.directory / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            self.check(path)
        self.assertFalse(path.exists())
        path.touch()
        with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
            self.check(path)
        self.assertEqual(path.stat().st_size, 0)

    def test_identity_and_corrupt_cash_rejected_without_repair(self):
        path = self.create("identity.db")
        before = self.dump(path)
        with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_BOOK_IDENTITY_MISMATCH"):
            self.check(path, session_id="2026-12-17")
        with self.assertRaisesRegex(ValueError, "LOCAL_VENUE_CONFIG_UNVERIFIED"):
            self.check(path, venue_config=_LocalVenueConfig("other", D("100000"), D(0), D(1)))
        self.assertEqual(self.dump(path), before)
        self.mutate(path, "UPDATE book_meta SET value='99999' WHERE key='cash'")
        before = self.dump(path)
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            self.check(path)
        self.assertEqual(self.dump(path), before)

    def seed_full_fill_history(self, path, *, reverse_sells=False,
                               extra_buy_position=None):
        """Disconnected fixture: identical occurrence times and non-sorted IDs."""
        stamp = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
        buy_id = "a" * 64
        first_id = "b" * 64
        second_id = "c" * 64
        extra_id = "d" * 64
        with closing(OfflineReservations(path, session_id=SESSION,
                                         storage_mode="reopen")) as book:
            with closing(OrderLedger(path, session_id=SESSION)) as ledger:
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA foreign_keys=ON")
                    venue = _LocalVenueLifecycle(db)
                    account = PaperAccount(D(100000), D(100000), D(100000),
                                           D(0), SESSION)
                    book.reserve_buy(
                        buy_id, account, BuyProposal("SPY", D(4), D(25), D(24)),
                        fee_budget=D("0.01"), reconciled=True)
                    history = [
                        (buy_id, "BUY", 4, D(25), D("0.01"), "buy-fill"),
                        (first_id, "SELL", 1, D(30), D(0), "z-sell"),
                        (second_id, "SELL", 2, D(30), D(0), "a-sell"),
                    ]
                    if extra_buy_position is not None:
                        # Reserve both BUYs while the legacy book is flat;
                        # post both before SELLs even when venue history differs.
                        book.reserve_buy(
                            extra_id, account, BuyProposal("SPY", D(1), D(60), D(59)),
                            fee_budget=D("0.01"), reconciled=True)
                        history.insert(extra_buy_position, (
                            extra_id, "BUY", 1, D(60), D("0.01"), "extra-buy"))
                    for oid, side, qty, price, fee, fid in history:
                        ledger.create(oid, symbol="SPY", side=side, qty=qty,
                                      limit_price=price,
                                      stop_price=price - D(1) if side == "BUY" else None,
                                      now=stamp)
                        ledger.mark_sent(oid, now=stamp)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            binding = venue.accept(
                                event_id="accept-" + fid, client_order_id=oid,
                                session_id=SESSION, policy_revision="r1",
                                symbol="SPY", side=side, quantity=qty,
                                limit_price=price, at=stamp)
                            fill = FillEvent(fid, binding.broker_order_id, oid,
                                             "SPY", side, qty, price, fee, stamp)
                            venue.terminate(binding, event_id="terminal-" + fid,
                                            kind="FILLED", at=stamp, fill=fill)
                            db.execute("COMMIT")
                        except BaseException:
                            if db.in_transaction:
                                db.execute("ROLLBACK")
                            raise
                        ledger.mark_acked(oid, binding.broker_order_id, now=stamp)
                        ledger.record_fill(oid, fid, qty, price, fee=fee,
                                           occurred_at=stamp, now=stamp)
                    book.record_hypothetical_fill(buy_id, "buy-fill", 4, D(25),
                                                  fee=D("0.01"))
                    if extra_buy_position is not None:
                        book.record_hypothetical_fill(extra_id, "extra-buy", 1, D(60),
                                                      fee=D("0.01"))
                    sells = [("z-sell", 1), ("a-sell", 2)]
                    if reverse_sells:
                        sells.reverse()
                    for fid, qty in sells:
                        book.record_hypothetical_sell(fid, "SPY", qty, D(30))
                    # Synthetic fixture only: independently seed the expected
                    # cursor from terminal events, not the production verifier.
                    orders, _, events = venue.snapshot()
                    db.executemany(
                        "INSERT INTO local_settlement_cursor_v1 VALUES (?,?,?,?,?,?)",
                        [(e[0], e[1], e[5], e[6], SESSION, "r1")
                         for e in events if e[3] == "FILLED"])
                    # Independently seed the fresh journal format for this
                    # deliberately non-owner historical fixture only.
                    bindings = {row[0]: row for row in orders}
                    prior = "0" * 64
                    for e in events:
                        origin = bindings[e[2]]
                        settled = (SESSION, "r1", e[5]) if e[3] == "FILLED" else (None, None, None)
                        fields = (e[0], e[1], e[3], origin[2], origin[3], *settled, prior)
                        encoded = json.dumps((fields, origin, e), ensure_ascii=True,
                                             separators=(",", ":")).encode("ascii")
                        digest = hashlib.sha256(b"alphora-settlement-journal-v1\x00" + encoded).hexdigest()
                        db.execute("INSERT INTO local_settlement_journal_v1 VALUES (?,?,?,?,?,?,?,?,?,?)",
                                   fields + (digest,))
                        prior = digest
                    return book.snapshot()

    def test_settled_preflight_binds_sell_posting_order(self):
        correct = self.create("ordered.db")
        wrong = self.create("reversed.db")
        good = self.seed_full_fill_history(correct)
        bad = self.seed_full_fill_history(wrong, reverse_sells=True)
        self.assertEqual(good.cash, bad.cash)
        self.assertEqual(good.cash, D("99989.99"))
        self.assertEqual(good.positions, (("SPY", 1, D("25.00")),))
        self.assertEqual(bad.positions, (("SPY", 1, D("25.01")),))
        self.assertEqual(good.realized_pnl, D("14.99"))
        self.assertEqual(bad.realized_pnl, D("15.00"))
        good_rows, bad_rows = self.dump(correct), self.dump(wrong)
        # Structural inspection intentionally permits both reconstructions.
        self.assertIsNone(self.check(correct))
        self.assertIsNone(self.check(wrong))
        self.assertIsNone(self.check(correct, settled_policy_revision="r1"))
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            self.check(wrong, settled_policy_revision="r1")
        self.assertEqual(self.dump(correct), good_rows)
        self.assertEqual(self.dump(wrong), bad_rows)

    def test_settled_preflight_rejects_wrong_or_malformed_policy(self):
        path = self.create("policy.db")
        self.seed_full_fill_history(path)
        before = self.dump(path)
        with self.assertRaises(FinancialTransactionError):
            self.check(path, settled_policy_revision="other")
        for bad in ("", 123):
            with self.subTest(policy=bad):
                with self.assertRaisesRegex(ValueError, "INVALID_LOCAL_VENUE_ID"):
                    self.check(path, settled_policy_revision=bad)
        self.assertEqual(self.dump(path), before)

    def test_settled_preflight_rejects_interleaved_buy_after_sell(self):
        good = self.create("buy-before-sells.db")
        bad = self.create("buy-between-sells.db")
        expected = self.seed_full_fill_history(good, extra_buy_position=1)
        observed = self.seed_full_fill_history(bad, extra_buy_position=2)
        self.assertEqual(expected.cash, D("99929.98"))
        self.assertEqual(expected.cash, observed.cash)
        self.assertEqual(expected.positions, observed.positions)
        self.assertEqual(expected.realized_pnl, observed.realized_pnl)
        good_rows, bad_rows = self.dump(good), self.dump(bad)
        for path, expected_ids in (
                (good, ["buy-fill", "extra-buy", "z-sell", "a-sell"]),
                (bad, ["buy-fill", "z-sell", "extra-buy", "a-sell"])):
            with closing(sqlite3.connect(path)) as db:
                _, _, events = _LocalVenueLifecycle(db).snapshot()
                self.assertEqual([row[5] for row in events if row[3] == "FILLED"],
                                 expected_ids)
            self.assertIsNone(self.check(path))
        self.assertIsNone(self.check(good, settled_policy_revision="r1"))
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "LOCAL_FULL_FILL_EVIDENCE_MISMATCH"):
            self.check(bad, settled_policy_revision="r1")
        self.assertEqual(self.dump(good), good_rows)
        self.assertEqual(self.dump(bad), bad_rows)

    def test_settled_preflight_requires_every_cursor_tuple_without_repair(self):
        mutations = (
            "DELETE FROM local_settlement_cursor_v1 WHERE sequence=2",
            "UPDATE local_settlement_cursor_v1 SET sequence=1 WHERE sequence=2",
            "UPDATE local_settlement_cursor_v1 SET event_id='wrong-event' WHERE sequence=2",
            "UPDATE local_settlement_cursor_v1 SET fill_digest='" + "0" * 64
            + "' WHERE sequence=2",
            "UPDATE local_settlement_cursor_v1 SET session_id='2026-12-17' WHERE sequence=2",
            "UPDATE local_settlement_cursor_v1 SET policy_revision='other' WHERE sequence=2",
        )
        for i, sql in enumerate(mutations):
            with self.subTest(sql=sql):
                path = self.create(f"cursor-{i}.db")
                self.seed_full_fill_history(path)
                before = self.dump(path)
                self.assertIsNone(self.check(path, settled_policy_revision="r1"))
                self.assertEqual(self.dump(path), before)
                self.mutate(path, sql)
                before = self.dump(path)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute(
                        "PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertIsNone(self.check(path))
                with self.assertRaisesRegex(
                        FinancialTransactionError, "LOCAL_SETTLEMENT_CURSOR_MISMATCH"):
                    self.check(path, settled_policy_revision="r1")
                self.assertEqual(self.dump(path), before)

    def test_settled_preflight_empty_and_legacy_cursorless_store(self):
        empty = self.create("empty-cursor.db")
        before = self.dump(empty)
        self.assertIsNone(self.check(empty, settled_policy_revision="r1"))
        self.assertEqual(self.dump(empty), before)
        legacy = self.create("legacy-cursorless.db")
        self.seed_full_fill_history(legacy)
        self.mutate(legacy, "DROP TABLE local_settlement_cursor_v1")
        before = self.dump(legacy)
        for kwargs in ({}, {"settled_policy_revision": "r1"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                    self.check(legacy, **kwargs)
                self.assertEqual(self.dump(legacy), before)


    def test_verified_owner_entry_requires_actual_connection_policy(self):
        for journal in ("DELETE", "WAL"):
            path = self.create("verified-" + journal + ".db")
            before = self.dump(path)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=" + journal)
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA recursive_triggers=ON")
                db.execute("PRAGMA synchronous=FULL")

                def owner(revision="r1"):
                    return _verified_settled_financial_write(
                        db, {"catalog": lambda: _catalog(db)}, {"catalog": ()},
                        session_id=SESSION, venue_config=CONFIG,
                        settled_policy_revision=revision)

                with owner():
                    self.assertTrue(db.in_transaction)
                    with closing(sqlite3.connect(path, timeout=0,
                                                 isolation_level=None)) as other:
                        with self.assertRaises(sqlite3.OperationalError):
                            other.execute("BEGIN IMMEDIATE")
                for setting, bad, good in (("foreign_keys", 0, 1),
                                           ("synchronous", 0, 2)):
                    with self.subTest(journal=journal, setting=setting):
                        db.execute(f"PRAGMA {setting}={bad}")
                        with self.assertRaisesRegex(FinancialConnectionPolicyError,
                                                    "UNSAFE:" + ("main." if setting == "synchronous" else "") + setting):
                            with owner():
                                self.fail("unsafe connection must not yield")
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(db.execute("PRAGMA " + setting).fetchone(), (bad,))
                        db.execute(f"PRAGMA {setting}={good}")
                for revision in (None, "", " ", 1):
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_SETTLED_POLICY_REQUIRED"):
                        with owner(revision):
                            self.fail("structural fallback must not yield")
                    self.assertFalse(db.in_transaction)
            self.assertEqual(self.dump(path), before)

    def test_verified_owner_entry_requires_full_not_structural_preflight(self):
        for journal in ("DELETE", "WAL"):
            path = self.create("verified-cursor-" + journal + ".db")
            self.seed_full_fill_history(path)
            self.mutate(path, "DELETE FROM local_settlement_cursor_v1 WHERE sequence=2")
            self.assertIsNone(self.check(path))
            before = self.dump(path)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=" + journal)
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA recursive_triggers=ON")
                db.execute("PRAGMA synchronous=FULL")
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "LOCAL_SETTLEMENT_CURSOR_MISMATCH"):
                    with _verified_settled_financial_write(
                            db, {"catalog": lambda: _catalog(db)}, {"catalog": ()},
                            session_id=SESSION, venue_config=CONFIG,
                            settled_policy_revision="r1"):
                        self.fail("inconsistent settled evidence must not yield")
                self.assertFalse(db.in_transaction)
            self.assertEqual(self.dump(path), before)
