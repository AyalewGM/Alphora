"""Restricted cursor coverage tests on detached synthetic SQLite evidence."""
import sqlite3
import unittest
from decimal import Decimal as D

from alphora._financial_transaction import FinancialTransactionError
from alphora._local_settlement_cursor import _SettlementCursor, _verify_posted_ids
from alphora.broker._local_venue_lifecycle import _full_fill_digest


class PostedCursorEconomicsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE local_settlement_cursor_v1(sequence INTEGER,event_id TEXT,
                fill_id TEXT,fill_digest TEXT,session_id TEXT,policy_revision TEXT);
            CREATE TABLE local_venue_lifecycle_v1(sequence INTEGER,event_id TEXT,
                kind TEXT,fill_id TEXT,fill_digest TEXT);
            CREATE TABLE local_venue_fill_v1(fill_id TEXT,broker_order_id TEXT,
                client_order_id TEXT,session_id TEXT,policy_revision TEXT,symbol TEXT,
                side TEXT,quantity INTEGER,price TEXT,fee TEXT,occurred_at TEXT,version INTEGER);
            CREATE TABLE orders(client_order_id TEXT,session_id TEXT,symbol TEXT,side TEXT);
            CREATE TABLE order_fills(fill_id TEXT,client_order_id TEXT,qty INTEGER,price TEXT,fee TEXT,
                occurred_at TEXT);
            CREATE TABLE buy_intents(id TEXT,symbol TEXT);
            CREATE TABLE hypothetical_fills(id TEXT,intent_id TEXT,qty INTEGER,price TEXT,fee TEXT);
            CREATE TABLE hypothetical_sells(id TEXT,sequence INTEGER,symbol TEXT,
                qty INTEGER,price TEXT,fee TEXT,basis_retired TEXT);
        """)
        self.expected = []
        for i, (side, qty, price, fee, basis) in enumerate((
                ("BUY", 60, "100", ".60", None),
                ("SELL", 24, "110", ".24", "2400.24"),
                ("BUY", 30, "120", ".30", None),
                ("SELL", 18, "125", ".18", "1963.82")), 1):
            ident, client = f"fill-{i}", f"order-{i}"
            session = "2026-12-16" if i < 3 else "2026-12-17"
            source = (ident, f"paper-{i}", client, session, "r1", "SPY", side,
                      qty, price, fee, "2026-12-16T15:00:00+00:00", 1)
            digest = _full_fill_digest(source)
            row = (i * 2, f"event-{i}", ident, digest, session, "r1")
            self.expected.append(row)
            self.db.execute("INSERT INTO local_venue_fill_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", source)
            self.db.execute("INSERT INTO local_venue_lifecycle_v1 VALUES(?,?,?,?,?)",
                            (i * 2, row[1], "FILLED", ident, digest))
            self.db.execute("INSERT INTO local_settlement_cursor_v1 VALUES(?,?,?,?,?,?)", row)
            self.db.execute("INSERT INTO orders VALUES(?,?,?,?)", (client, session, "SPY", side))
            self.db.execute("INSERT INTO order_fills VALUES(?,?,?,?,?,?)",
                            (ident, client, qty, price, fee, source[10]))
            if side == "BUY":
                self.db.execute("INSERT INTO buy_intents VALUES(?,?)", (client, "SPY"))
                self.db.execute("INSERT INTO hypothetical_fills VALUES(?,?,?,?,?)",
                                (ident, client, qty, price, fee))
            else:
                self.db.execute("INSERT INTO hypothetical_sells VALUES(?,?,?,?,?,?,?)",
                                (ident, i // 2, "SPY", qty, price, fee, basis))
        self.expected = tuple(self.expected)

    def verify(self):
        return _verify_posted_ids(_SettlementCursor(self.db), self.expected)

    def test_ordered_economics_and_origin_coverage(self):
        before = tuple(self.db.iterdump())
        replay = self.verify()
        self.assertEqual(D("100000") - replay.spent_cash + replay.sold_cash, D("95288.68"))
        self.assertEqual(replay.holdings, {"SPY": (48, D("5236.84"))})
        self.assertEqual(replay.realized, D("525.52"))
        self.assertEqual(tuple(self.db.iterdump()), before)

    def test_equal_ids_do_not_prove_side_origin_or_economics(self):
        for statement in (
                "UPDATE orders SET side='SELL' WHERE client_order_id='order-1'",
                "UPDATE orders SET session_id='2026-12-17' WHERE client_order_id='order-1'",
                "UPDATE order_fills SET fee='.61' WHERE fill_id='fill-1'",
                "UPDATE order_fills SET occurred_at='2026-12-16T15:01:00+00:00' WHERE fill_id='fill-1'",
                "UPDATE hypothetical_fills SET fee='.61' WHERE id='fill-1'",
                "UPDATE local_venue_lifecycle_v1 SET event_id='wrong' WHERE sequence=2",
                "UPDATE local_venue_fill_v1 SET price='101' WHERE fill_id='fill-1'",
                "UPDATE hypothetical_sells SET sequence=7 WHERE id='fill-2'",
                "UPDATE hypothetical_sells SET basis_retired='2400.25' WHERE id='fill-2'",
        ):
            with self.subTest(statement=statement):
                self.db.execute("SAVEPOINT mutation")
                self.db.execute(statement)
                before = tuple(self.db.iterdump())
                with self.assertRaises((FinancialTransactionError, ValueError)):
                    self.verify()
                self.assertEqual(tuple(self.db.iterdump()), before)
                self.db.execute("ROLLBACK TO mutation")
                self.db.execute("RELEASE mutation")
        self.verify()

    def test_receipt_instant_precision_and_offset(self):
        for value, accepted in (
                ("2026-12-16T10:00:00-05:00", True),
                ("2026-12-16T15:00:00.000000Z", True),
                ("2026-12-16T15:00:00.000001+00:00", False),
                ("2026-12-16T15:00:00.0000001+00:00", False),
                ("2026-12-16T15:00:00.0000009+00:00", False),
                ("2026-12-16T15:00:00", False),
                ("2026-12-16T14:00:00-00:60", False),
                ("not-a-time", False)):
            with self.subTest(value=value):
                self.db.execute("SAVEPOINT mutation")
                try:
                    self.db.execute("UPDATE order_fills SET occurred_at=? WHERE fill_id='fill-1'",
                                    (value,))
                    before = tuple(self.db.iterdump())
                    if accepted:
                        self.verify()
                    else:
                        with self.assertRaises(FinancialTransactionError):
                            self.verify()
                    self.assertEqual(tuple(self.db.iterdump()), before)
                finally:
                    self.db.execute("ROLLBACK TO mutation")
                    self.db.execute("RELEASE mutation")
        self.verify()

    def test_source_overprecision_rejected_even_with_matching_digest(self):
        source = list(self.db.execute(
            "SELECT * FROM local_venue_fill_v1 WHERE fill_id='fill-1'").fetchone())
        source[10] = "2026-12-16T15:00:00.0000009+00:00"
        digest = _full_fill_digest(source)
        self.db.execute("UPDATE local_venue_fill_v1 SET occurred_at=? WHERE fill_id='fill-1'",
                        (source[10],))
        self.db.execute("UPDATE local_venue_lifecycle_v1 SET fill_digest=? WHERE fill_id='fill-1'",
                        (digest,))
        self.db.execute("UPDATE local_settlement_cursor_v1 SET fill_digest=? WHERE fill_id='fill-1'",
                        (digest,))
        first = self.expected[0]
        expected = ((first[0], first[1], first[2], digest, first[4], first[5]),) + self.expected[1:]
        with self.assertRaises(FinancialTransactionError):
            _verify_posted_ids(_SettlementCursor(self.db), expected)

    def test_raw_orphan_and_duplicate_receipts_not_hidden_by_join(self):
        for statement in (
                "INSERT INTO order_fills VALUES('orphan','missing',1,'1','0','2026-12-16T15:00:00+00:00')",
                "INSERT INTO hypothetical_fills VALUES('orphan','missing',1,'1','0')",
                "INSERT INTO order_fills SELECT * FROM order_fills WHERE fill_id='fill-1'",
                "INSERT INTO hypothetical_fills SELECT * FROM hypothetical_fills WHERE id='fill-1'",
                "INSERT INTO hypothetical_sells SELECT * FROM hypothetical_sells WHERE id='fill-2'",
        ):
            with self.subTest(statement=statement):
                self.db.execute("SAVEPOINT mutation")
                self.db.execute(statement)
                before = tuple(self.db.iterdump())
                with self.assertRaises(FinancialTransactionError):
                    self.verify()
                self.assertEqual(tuple(self.db.iterdump()), before)
                self.db.execute("ROLLBACK TO mutation")
                self.db.execute("RELEASE mutation")
        self.verify()

    def test_missing_cursor_row_and_reordered_receipts_rejected(self):
        with self.assertRaises(FinancialTransactionError):
            _verify_posted_ids(_SettlementCursor(self.db), self.expected[::-1])
        self.db.execute("DELETE FROM local_settlement_cursor_v1 WHERE sequence=2")
        with self.assertRaises(FinancialTransactionError):
            self.verify()


class SettlementJournalLifecycleTimeTests(unittest.TestCase):
    """Detached evidence: a valid hash is not proof of causal ordering."""

    def projection(self, kind, terminal_at):
        from types import SimpleNamespace
        from alphora._local_settlement_cursor import _journal_projection

        session, policy = "2026-12-16", "r1"
        a, b = "paper-00000001", "paper-00000003"
        orders = ((a, "a", session, policy, "SPY", "BUY", 1, "100"),
                  (b, "b", session, policy, "SPY", "BUY", 1, "100"))
        digest = "a" * 64
        effect = "fill-a" if kind == "FILLED" else None
        events = (
            (1, "accept-a", a, "ACCEPTED", "2026-12-16T15:00:00Z", None, None),
            (2, "terminal-a", a, kind, terminal_at, effect,
             digest if effect else None),
            # Independent order: global sequence, not wall-clock sorting.
            (3, "accept-b", b, "ACCEPTED", "2026-12-16T14:00:00Z", None, None),
            (4, "fill-b", b, "FILLED", "2026-12-16T14:00:01Z", "fill-b", digest),
        )
        posted = ((4, "fill-b", "fill-b", digest, session, policy),)
        if effect:
            posted = ((2, "terminal-a", effect, digest, session, policy),) + posted
        venue = SimpleNamespace(snapshot=lambda: (orders, (), events))
        return _journal_projection(venue, posted)

    def test_each_terminal_must_not_precede_its_own_acceptance(self):
        for kind in ("FILLED", "CANCELLED", "EXPIRED"):
            with self.subTest(kind=kind):
                with self.assertRaises(FinancialTransactionError):
                    self.projection(kind, "2026-12-16T14:59:59.999999Z")

    def test_equal_instant_and_later_terminal_remain_valid(self):
        for kind in ("FILLED", "CANCELLED", "EXPIRED"):
            for at in ("2026-12-16T10:00:00-05:00",
                       "2026-12-16T15:00:00.000001Z"):
                with self.subTest(kind=kind, at=at):
                    journal = self.projection(kind, at)
                    self.assertEqual(tuple(row[2] for row in journal),
                                     ("ACCEPTED", kind, "ACCEPTED", "FILLED"))
                    self.assertEqual(tuple(row[0] for row in journal), (1, 2, 3, 4))
