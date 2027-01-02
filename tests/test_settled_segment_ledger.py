"""Actual SQLite order replay across a staged V3 boundary; synthetic pins.

Not a common financial successor, economic settlement or operational rollover.
"""
from contextlib import closing
from dataclasses import astuple, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from alphora.orders import OrderLedger, LedgerIntegrityError
from alphora._financial_preflight import _catalog
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora._segment_receipt_persistence_v3 import _install_segment_receipts_locked, _encode
from alphora._session_segment_history import _SessionBoundaryV3

OLD = "2026-12-29"
NEW = "2026-12-30"
OID = "a" * 64
OID2 = "b" * 64
AT = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)


def digest(n):
    return f"{n:064x}"


def frame(value, *, sort=False):
    return sha256(json.dumps(value, sort_keys=sort, ensure_ascii=True,
                             separators=(",", ":")).encode("ascii")).hexdigest()


class SettledSegmentLedgerTests(unittest.TestCase):
    def test_cumulative_cash_anchor_is_exact_not_marked_opening_equity(self):
        from decimal import Inexact, Rounded, localcontext
        from alphora._financial_transaction import FinancialTransactionError
        from alphora._local_settlement_cursor import _require_replay_matches_book
        from alphora.reservations import _BookReplay, PaperBookSnapshot

        # Synthetic economic history only, not authenticated session rollover.
        with localcontext() as context:
            context.prec = 50
            replay = _BookReplay()
            replay.buy("SPY", 100, D("50"), D("1"))
            replay.sell("SPY", 40, D("60"), D("1"), D("2000.40"))
            replay.buy("SPY", 20, D("55"), D("1"))
        snapshot = PaperBookSnapshot(
            cash=D("96297"), reserved_cash=D("0"), available_cash=D("96297"),
            positions=(("SPY", 80, D("4101.60")),), pending=(),
            halted=False, session_id=NEW, realized_pnl=D("398.60"))
        for precision in (3, 28, 80):
            with self.subTest(precision=precision), localcontext() as context:
                context.prec = precision
                context.traps[Inexact] = context.traps[Rounded] = True
                _require_replay_matches_book(replay, snapshot)
                for cash in (D("96296.99"), D("96297.01"), D("100697"),
                             D("NaN"), D("1e999999")):
                    with self.assertRaisesRegex(
                            FinancialTransactionError,
                            "^LOCAL_SETTLEMENT_CURSOR_MISMATCH$"):
                        _require_replay_matches_book(replay, replace(snapshot, cash=cash))

    def test_exact_v3_replay_constructs_cumulative_economics_under_traps(self):
        from decimal import Inexact, Rounded, ROUND_UP, localcontext
        from alphora._financial_transaction import FinancialTransactionError
        from alphora._local_settlement_cursor import (
            _ExactSegmentReplay, _require_replay_matches_book)
        from alphora.reservations import PaperBookSnapshot

        snapshot = PaperBookSnapshot(
            cash=D("96297"), reserved_cash=D("0"), available_cash=D("96297"),
            positions=(("SPY", 80, D("4101.60")),), pending=(),
            halted=False, session_id=NEW, realized_pnl=D("398.60"))
        for precision in (3, 28, 80):
            with self.subTest(precision=precision), localcontext() as context:
                context.prec = precision
                context.rounding = ROUND_UP
                context.traps[Inexact] = context.traps[Rounded] = True
                replay = _ExactSegmentReplay()
                replay.buy("SPY", 100, D("50"), D("1"))
                replay.sell("SPY", 40, D("60"), D("1"), D("2000.40"))
                replay.buy("SPY", 20, D("55"), D("1"))
                _require_replay_matches_book(replay, snapshot)
                before = (dict(replay.holdings), replay.spent_cash,
                          replay.sold_cash, replay.realized)
                with self.assertRaises(FinancialTransactionError):
                    replay.sell("SPY", 80, D("1"), D("80.01"), D("4101.60"))
                with self.assertRaises(FinancialTransactionError):
                    replay.sell("SPY", 80, D("55"), D("1"), D("4101.59"))
                self.assertEqual((replay.holdings, replay.spent_cash,
                                  replay.sold_cash, replay.realized), before)
                for fee, retired, remaining in (("0.01", "1.00", "1.01"),
                                                 ("0.03", "1.02", "1.01")):
                    tie = _ExactSegmentReplay()
                    tie.buy("SPY", 2, D("1"), D(fee))
                    tie.sell("SPY", 1, D("2"), D("0"), D(retired))
                    self.assertEqual(tie.holdings, {"SPY": (1, D(remaining))})
                subcent = _ExactSegmentReplay()
                subcent.buy("SPY", 1, D("1.00000000000000000001"), D("0"))
                subcent.sell("SPY", 1, D("1.00000000000000000002"), D("0"),
                             D("1.00000000000000000001"))
                self.assertEqual(subcent.realized, D("0.00000000000000000001"))

    def receipts(self, *, side="buy", order=OID, head=None, economic_head=None,
                 second=None):
        scope = ("portfolio", "authority", "epoch", OLD)
        origin = frame(dict(domain="alphora-order-origin-history-v1",
                            session_id=OLD, event_count=0, tip=digest(0)), sort=True)
        admit = _ReceiptV2(scope, 1, 1, 1, "admit-" + side, "admission",
                           digest(0), digest(1), digest(2), digest(10), digest(11), order)
        admit = replace(admit, request_digest=_request_digest_v2(admit))
        settle = _ReceiptV2(scope, 1, 1, 2, "settle-" + side, "settlement",
                            digest(0), digest(2), digest(3), digest(11), digest(12),
                            order, "admission")
        settle = replace(settle, request_digest=_request_digest_v2(settle))
        history = (admit, settle)
        if second is not None:
            a2 = _ReceiptV2(scope, 1, 1, 3, "admit-buy", "admission2",
                            digest(0), digest(3), digest(5), digest(12), digest(15), second)
            a2 = replace(a2, request_digest=_request_digest_v2(a2))
            s2 = _ReceiptV2(scope, 1, 1, 4, "settle-buy", "settlement2",
                            digest(0), digest(5), digest(6), digest(15), digest(16),
                            second, "admission2")
            s2 = replace(s2, request_digest=_request_digest_v2(s2))
            history += (a2, s2)
        boundary = _SessionBoundaryV3(len(history) + 1, "boundary", OLD, NEW, 1, 2, 1,
                                      history[-1].expected, head or digest(4),
                                      history[-1].economic_expected,
                                      economic_head or digest(13),
                                      digest(80), digest(81), origin)
        history += (boundary,)
        chain = frame(("alphora-segment-genesis-v3", scope, 1, 1,
                       digest(1), digest(10), origin))
        for row in history:
            tag = "boundary-v3" if type(row) is _SessionBoundaryV3 else "observation-or-order-v2"
            chain = frame(("alphora-segment-chain-v3", chain, tag, astuple(row)))
        pins = dict(genesis_scope=scope, genesis_session_revision=1, policy_revision=1,
                    genesis=digest(1), economic_genesis=digest(10),
                    origin_history_receipt=origin, pinned_revision=len(history),
                    pinned_scope=(*scope[:3], NEW), pinned_session_revision=2,
                    pinned_head=boundary.expected, pinned_economic_head=boundary.economic_expected,
                    pinned_chain=chain)
        return history, pins

    @staticmethod
    def set_history(db, rows):
        db.execute("DELETE FROM main.financial_operation_receipts_v3")
        db.executemany("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                       [(row.successor, row.instance, _encode(row)) for row in rows])

    @staticmethod
    def evidence(db):
        return tuple(tuple(db.execute("SELECT * FROM main." + table + " ORDER BY rowid"))
                     for table in ("orders", "order_events", "order_fills", "sqlite_sequence"))

    def test_ordered_book_replay_buy_sell_reentry_and_exact_sell_fee(self):
        from decimal import localcontext
        from alphora.reservations import _BookReplay

        # Actual shared economic replay helper, not a committed rollover.
        replay = _BookReplay()
        replay.buy("SPY", 10, D("50"), D(".50"))
        replay.sell("SPY", 5, D("60"), D(".25"), D("250.25"))
        replay.buy("SPY", 10, D("70"), D(".50"))
        self.assertEqual(replay.holdings, {"SPY": (15, D("950.75"))})
        self.assertEqual(replay.realized, D("49.50"))
        self.assertEqual(D("100000") - replay.spent_cash + replay.sold_cash,
                         D("99098.75"))
        for precision in (3, 28, 80):
            with self.subTest(precision=precision):
                invalid = _BookReplay()
                invalid.buy("SPY", 1, D("10"), D("0"))
                valid = _BookReplay()
                valid.buy("SPY", 1, D("10"), D("0"))
                with localcontext() as context:
                    context.prec = precision
                    # At precision 3, 99.99 rounds up to 100 during
                    # multiplication; an excess fee must still fail.
                    with self.assertRaisesRegex(ValueError, "^BOOK_STATE_CORRUPT$"):
                        invalid.sell("SPY", 1, D("99.99"), D("100"), D("10"))
                    self.assertEqual(invalid.holdings, {"SPY": (1, D("10"))})
                    self.assertEqual(invalid.sold_cash, D("0"))
                    self.assertEqual(invalid.realized, D("0"))
                    # At precision 3, 100.49 rounds down to 100; an
                    # exactly equal fee must not be falsely rejected.
                    valid.sell("SPY", 1, D("100.49"), D("100.49"), D("10"))
                    self.assertEqual(valid.holdings, {})
                    self.assertEqual(valid.sold_cash, D("0"))
                    self.assertEqual(valid.realized, D("-10"))

    def test_settled_old_origin_replay_without_relabel_or_legacy_bypass(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), TemporaryDirectory() as directory:
                path = Path(directory) / "ledger.db"
                with closing(OrderLedger(path, session_id=OLD)) as old:
                    old._db.execute("PRAGMA journal_mode=" + journal)
                    old.create(OID, symbol="SPY", side="BUY", qty=10, limit_price=D("50"), now=AT)
                    old.mark_sent(OID, now=AT + timedelta(seconds=1))
                    old.mark_acked(OID, "paper-1", now=AT + timedelta(seconds=2))
                    stamp = AT + timedelta(seconds=3)
                    filled = old.record_fill(OID, "f1", 10, D("49"), fee=D("0.25"),
                                             occurred_at=stamp, now=stamp)
                    db = old._db
                    before = self.evidence(db)
                    db.execute("BEGIN IMMEDIATE")
                    _install_segment_receipts_locked(db)
                    rows, pins = self.receipts()
                    self.set_history(db, rows)
                    # Fixture only: advance active metadata without rewriting
                    # the accepted order identity or canonical event history.
                    db.execute("UPDATE ledger_meta SET value=? WHERE key='session_id'", (NEW,))
                    db.commit()
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    active = OrderLedger.__new__(OrderLedger)
                    active._db, active._session = db, NEW
                    catalog = _catalog(db)
                    changes = db.total_changes
                    with self.assertRaises(LedgerIntegrityError):
                        active._verify()
                    for _ in range(2):
                        self.assertEqual(active._verify_settled_segment_rows_locked(catalog, pins=pins),
                                         {OID: filled})
                    self.assertEqual(db.total_changes, changes)
                    self.assertEqual(self.evidence(db), before)
                    for wrong in (dict(side="sell"), dict(order="b" * 64)):
                        changed, bad_pins = self.receipts(**wrong)
                        self.set_history(db, changed)
                        with self.assertRaises(LedgerIntegrityError):
                            active._verify_settled_segment_rows_locked(catalog, pins=bad_pins)
                    self.set_history(db, rows)
                    db.execute("UPDATE orders SET session_id=? WHERE client_order_id=?", (NEW, OID))
                    with self.assertRaises(LedgerIntegrityError):
                        active._verify_settled_segment_rows_locked(catalog, pins=pins)
                    db.execute("UPDATE orders SET session_id=? WHERE client_order_id=?", (OLD, OID))
                    db.execute("DELETE FROM financial_operation_receipts_v3 WHERE successor=2")
                    with self.assertRaises(ValueError):
                        active._verify_settled_segment_rows_locked(catalog, pins=pins)
                    db.rollback()
                    self.assertEqual(self.evidence(db), before)
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(active._verify_settled_segment_rows_locked(catalog, pins=pins),
                                     {OID: filled})
                    db.rollback()

    def test_settled_cursor_preserves_origin_and_economics(self):
        """Real ledger and venue, detached book rows and synthetic pinned boundary."""
        from alphora._financial_preflight import _financial_state_evidence_locked
        from alphora._financial_transaction import FinancialTransactionError
        from alphora._local_settlement_cursor import (
            _install_local_settlement_cursor, _journal_projection, _observed_rows,
            _verify_settled_segment_cursor_locked, _ExactSegmentReplay,
        )
        from alphora.broker._local_venue_events import _install_local_venue_events
        from alphora.broker._local_venue_lifecycle import (
            _install_local_venue_lifecycle, _LocalVenueLifecycle,
        )
        from alphora.broker.base import FillEvent
        from alphora.reservations import _BOOK_TABLE_DDL

        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), TemporaryDirectory() as directory:
                path = Path(directory) / "cursor.db"
                with closing(OrderLedger(path, session_id=OLD)) as old:
                    db = old._db
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("BEGIN IMMEDIATE")
                    for name in ("book_meta", "buy_intents", "hypothetical_fills",
                                 "hypothetical_sells"):
                        db.execute(_BOOK_TABLE_DDL[name])
                    _install_local_venue_events(db)
                    _install_local_venue_lifecycle(db)
                    _install_local_settlement_cursor(db)
                    db.commit()
                    old.create(OID, symbol="SPY", side="BUY", qty=10,
                               limit_price=D("50"), stop_price=D("48"), now=AT)
                    old.mark_sent(OID, now=AT + timedelta(seconds=1))
                    ack = AT + timedelta(seconds=2)
                    stamp = AT + timedelta(seconds=3)
                    db.execute("BEGIN IMMEDIATE")
                    venue = _LocalVenueLifecycle(db)
                    binding = venue.accept(event_id="accept", client_order_id=OID,
                                           session_id=OLD, policy_revision="r1",
                                           symbol="SPY", side="BUY", quantity=10,
                                           limit_price=D("50"), at=ack)
                    venue.terminate(binding, event_id="terminal", kind="FILLED",
                                    at=stamp, fill=FillEvent(
                                        "f1", binding.broker_order_id, OID, "SPY",
                                        "BUY", 10, D("49"), D(".25"), stamp))
                    db.commit()
                    old.mark_acked(OID, binding.broker_order_id, now=ack)
                    old.record_fill(OID, "f1", 10, D("49"), fee=D(".25"),
                                    occurred_at=stamp, now=stamp)
                    # A second real order and venue fill make settlement
                    # chronology distinguishable from set membership.
                    start2 = AT + timedelta(seconds=4)
                    ack2 = start2 + timedelta(seconds=2)
                    stamp2 = start2 + timedelta(seconds=3)
                    old.create(OID2, symbol="SPY", side="BUY", qty=10,
                               limit_price=D("50"), stop_price=D("48"), now=start2)
                    old.mark_sent(OID2, now=start2 + timedelta(seconds=1))
                    db.execute("BEGIN IMMEDIATE")
                    binding2 = venue.accept(event_id="accept2", client_order_id=OID2,
                                            session_id=OLD, policy_revision="r1",
                                            symbol="SPY", side="BUY", quantity=10,
                                            limit_price=D("50"), at=ack2)
                    venue.terminate(binding2, event_id="terminal2", kind="FILLED",
                                    at=stamp2, fill=FillEvent(
                                        "f2", binding2.broker_order_id, OID2, "SPY",
                                        "BUY", 10, D("49"), D(".25"), stamp2))
                    db.commit()
                    old.mark_acked(OID2, binding2.broker_order_id, now=ack2)
                    old.record_fill(OID2, "f2", 10, D("49"), fee=D(".25"),
                                    occurred_at=stamp2, now=stamp2)
                    db.execute("BEGIN IMMEDIATE")
                    # Detached accounting fixture; no operational settlement.
                    db.execute("INSERT INTO buy_intents VALUES (?,?,?,?,?,?,?,?,?)",
                               (OID, "SPY", 10, "50", "48", "1", 10, "0.25", "FILLED"))
                    db.execute("INSERT INTO hypothetical_fills VALUES (?,?,?,?,?)",
                               ("f1", OID, 10, "49", "0.25"))
                    db.execute("INSERT INTO buy_intents VALUES (?,?,?,?,?,?,?,?,?)",
                               (OID2, "SPY", 10, "50", "48", "1", 10, "0.25", "FILLED"))
                    db.execute("INSERT INTO hypothetical_fills VALUES (?,?,?,?,?)",
                               ("f2", OID2, 10, "49", "0.25"))
                    observed = _observed_rows(venue, OLD, "r1")
                    db.executemany("INSERT INTO local_settlement_cursor_v1 VALUES (?,?,?,?,?,?)",
                                   observed)
                    db.executemany("INSERT INTO local_settlement_journal_v1 VALUES (?,?,?,?,?,?,?,?,?,?)",
                                   _journal_projection(venue, observed))
                    _install_segment_receipts_locked(db)
                    db.execute("UPDATE ledger_meta SET value=? WHERE key='session_id'", (NEW,))
                    catalog = _catalog(db)
                    head, economic = (_financial_state_evidence_locked(db, catalog, domain=d)[0]
                                      for d in ("receipt-content-v3", "receipt-economics-v3"))
                    history, pins = self.receipts(head=head, economic_head=economic,
                                                  second=OID2)
                    self.set_history(db, history)
                    full = _financial_state_evidence_locked(db, catalog)[0]
                    db.commit()
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    ledger = OrderLedger.__new__(OrderLedger)
                    ledger._db, ledger._session = db, NEW
                    venue = _LocalVenueLifecycle(db)
                    args = dict(ledger=ledger, venue=venue, pins=pins,
                                settled_policy_revision="r1", pinned_full_commitment=full)
                    before = tuple(db.iterdump())
                    for _ in range(2):
                        rows, replay = _verify_settled_segment_cursor_locked(db, catalog, **args)
                        self.assertEqual(rows, observed)
                        self.assertIs(type(replay), _ExactSegmentReplay)
                        self.assertEqual(replay.holdings, {"SPY": (20, D("980.50"))})
                        self.assertEqual(D(100000) - replay.spent_cash + replay.sold_cash,
                                         D("99019.50"))
                    self.assertEqual(tuple(db.iterdump()), before)
                    with self.assertRaises((ValueError, FinancialTransactionError)):
                        _verify_settled_segment_cursor_locked(
                            db, catalog, **dict(args, settled_policy_revision="r2"))
                    for mutation in (
                            "UPDATE local_venue_fill_v1 SET fee='0.26'",
                            "UPDATE local_venue_order_v1 SET policy_revision='r2'",
                            "UPDATE local_venue_order_v1 SET session_id='2026-12-30'",
                            "DELETE FROM local_settlement_cursor_v1",
                            "DELETE FROM local_settlement_journal_v1 WHERE sequence=2"):
                        db.execute("SAVEPOINT mutation")
                        db.execute(mutation)
                        with self.assertRaises((ValueError, FinancialTransactionError)):
                            _verify_settled_segment_cursor_locked(db, catalog, **args)
                        db.execute("ROLLBACK TO mutation")
                        db.execute("RELEASE mutation")
                    self.assertEqual(tuple(db.iterdump()), before)
                    # Rebuild the complete structural chain with the two
                    # valid order/settlement pairs reversed. The economic
                    # and content heads remain identical; only the persisted
                    # history and full commitment change.
                    db.execute("SAVEPOINT chronology")
                    try:
                        swapped, swapped_pins = self.receipts(
                            order=OID2, second=OID, head=pins["pinned_head"],
                            economic_head=pins["pinned_economic_head"])
                        self.set_history(db, swapped)
                        swapped_full = _financial_state_evidence_locked(db, catalog)[0]
                        self.assertNotEqual(swapped_full, full)
                        changed = db.total_changes
                        with self.assertRaisesRegex(
                                FinancialTransactionError,
                                "^LOCAL_SETTLEMENT_CURSOR_MISMATCH$"):
                            _verify_settled_segment_cursor_locked(
                                db, catalog, **dict(args, pins=swapped_pins,
                                                    pinned_full_commitment=swapped_full))
                        self.assertEqual(db.total_changes, changed)
                    finally:
                        db.execute("ROLLBACK TO chronology")
                        db.execute("RELEASE chronology")
                    # Deliberately construct inconsistent-but-pinned synthetic
                    # states. Refresh ALL commitment domains and chain pins,
                    # so a stale digest cannot satisfy semantic rejection.
                    for mutation in (
                            "UPDATE buy_intents SET limit_price='51'",
                            "UPDATE buy_intents SET stop_price='47'",
                            "UPDATE buy_intents SET qty=11",
                            "UPDATE buy_intents SET filled=9",
                            "UPDATE buy_intents SET status='OPEN'",
                            "UPDATE buy_intents SET fees_paid='0.26'",
                            "UPDATE buy_intents SET fee_budget='0.24'",
                            "UPDATE buy_intents SET fee_budget='0.251'",
                            "UPDATE buy_intents SET fee_budget='1.001'",
                            "UPDATE buy_intents SET symbol='QQQ'",
                            "INSERT INTO buy_intents VALUES "
                            "('unmatched','SPY',1,'50','48','1',0,'0','OPEN')"):
                        with self.subTest(semantic=mutation):
                            db.execute("SAVEPOINT semantic")
                            try:
                                db.execute(mutation)
                                h, e = (_financial_state_evidence_locked(
                                    db, catalog, domain=d)[0] for d in
                                    ("receipt-content-v3", "receipt-economics-v3"))
                                bad_history, bad_pins = self.receipts(
                                    head=h, economic_head=e, second=OID2)
                                self.set_history(db, bad_history)
                                bad_full = _financial_state_evidence_locked(db, catalog)[0]
                                self.assertNotEqual(bad_full, full)
                                bad_args = dict(args, pins=bad_pins,
                                                pinned_full_commitment=bad_full)
                                changed = db.total_changes
                                with self.assertRaisesRegex(
                                        FinancialTransactionError,
                                        "^LOCAL_SETTLEMENT_CURSOR_MISMATCH$"):
                                    _verify_settled_segment_cursor_locked(
                                        db, catalog, **bad_args)
                                self.assertEqual(db.total_changes, changed)
                            finally:
                                db.execute("ROLLBACK TO semantic")
                                db.execute("RELEASE semantic")
                    self.assertEqual(tuple(db.iterdump()), before)
                    db.rollback()
