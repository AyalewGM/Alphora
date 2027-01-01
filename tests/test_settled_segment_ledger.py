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
AT = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)


def digest(n):
    return f"{n:064x}"


def frame(value, *, sort=False):
    return sha256(json.dumps(value, sort_keys=sort, ensure_ascii=True,
                             separators=(",", ":")).encode("ascii")).hexdigest()


class SettledSegmentLedgerTests(unittest.TestCase):
    def receipts(self, *, side="buy", order=OID):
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
        boundary = _SessionBoundaryV3(3, "boundary", OLD, NEW, 1, 2, 1,
                                      digest(3), digest(4), digest(12), digest(13),
                                      digest(80), digest(81), origin)
        history = (admit, settle, boundary)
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
