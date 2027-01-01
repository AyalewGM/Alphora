import unittest
from dataclasses import replace
from unittest.mock import patch

from alphora._receipt_transition_v2 import (
    _ReceiptV2, _classify_receipt_v2, _wire_size, _settlement_wire_bound,
    _request_digest_v2,
)


def digest(n):
    return format(n, "064x")


class ReceiptTransitionV2Tests(unittest.TestCase):
    def setUp(self):
        self.history = ()
        self.scope = ("portfolio", "authority", "epoch", "session")
        self.headroom = (10, 20000, 4, 5000)

    def make(self, kind, instance, order=None, admission=None):
        n = len(self.history) + 1
        last = self.history[-1] if self.history else None
        economic = last.economic_expected if last else digest(100)
        row = _ReceiptV2(
            self.scope, 2, 3, n, kind, instance, digest(200 + n),
            last.expected if last else digest(0), digest(n),
            economic, economic if kind == "observe-mark" else digest(100 + n),
            order, admission)
        return replace(row, request_digest=_request_digest_v2(row))

    def classify(self, row, **overrides):
        last = self.history[-1] if self.history else None
        args = dict(owner={
            "admit-buy": "buy-admission", "settle-buy": "buy-settlement",
            "admit-sell": "sell-admission", "settle-sell": "sell-settlement",
            "observe-mark": "checkpoint-observer",
        }[row.kind], genesis=digest(0), economic_genesis=digest(100),
            pinned_scope=self.scope, pinned_session_revision=2, pinned_policy_revision=3,
            pinned_revision=len(self.history),
            pinned_head=last.expected if last else digest(0),
            pinned_economic_head=last.economic_expected if last else digest(100),
            now=10, deadline=11, mark_headroom=self.headroom)
        args.update(overrides)
        return _classify_receipt_v2(self.history, row, **args)

    def append(self, kind, instance, order=None, admission=None):
        row = self.make(kind, instance, order, admission)
        self.assertEqual(self.classify(row), ("FRESH_CANDIDATE", row))
        self.history += (row,)
        return row

    def test_interleaved_observations_preserve_linked_economic_receipts(self):
        self.append("admit-buy", "buy-a", "order-buy")
        mark_a = self.append("observe-mark", "mark-a")
        self.append("settle-buy", "fill-a", "order-buy", "buy-a")
        self.append("admit-sell", "sell-a", "order-sell")
        mark_b = self.append("observe-mark", "mark-b")
        self.append("settle-sell", "fill-b", "order-sell", "sell-a")
        self.assertEqual([r.successor for r in self.history], list(range(1, 7)))
        for mark in (mark_a, mark_b):
            self.assertEqual(mark.economic_prior, mark.economic_expected)
            self.assertEqual(self.classify(mark, now=20, deadline=11),
                             ("HISTORICAL_READ_ONLY", mark))
        with self.assertRaises(ValueError):
            self.classify(replace(mark_a, request_digest=digest(999)))
        with self.assertRaises(ValueError):
            self.classify(self.make("settle-sell", "another-fill", "order-sell", "sell-a"))
        self.assertEqual(len(self.history), 6)

    def test_fresh_requires_current_cas_typed_owner_and_deadline(self):
        row = self.make("observe-mark", "mark-a")
        for overrides in (dict(owner="buy-admission"), dict(deadline=None),
                          dict(deadline=10), dict(pinned_revision=1),
                          dict(pinned_head=digest(999)),
                          dict(pinned_economic_head=digest(999)),
                          dict(pinned_scope=("portfolio", "authority", "epoch", "other")),
                          dict(pinned_session_revision=1), dict(pinned_policy_revision=1)):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.classify(row, **overrides)
        for bad in (replace(row, successor=2), replace(row, prior=digest(999)),
                    replace(row, economic_expected=digest(999)),
                    replace(row, order="order")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.classify(replace(bad, request_digest=_request_digest_v2(bad)))
        self.assertEqual(self.history, ())

    def test_mark_cannot_consume_reserved_wire_headroom(self):
        row = self.make("observe-mark", "mark-a")
        size = _wire_size(row)
        self.assertEqual(self.classify(row, mark_headroom=(5, size+1000, 4, 1000)),
                         ("FRESH_CANDIDATE", row))
        for budget in (None, (4, size+1000, 4, 1000), (5, size+999, 4, 1000),
                       (True, size+1000, 0, 1000)):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                self.classify(row, mark_headroom=budget)

        with patch("alphora._receipt_transition_v2._MAX_HISTORY", 4):
            with self.assertRaises(ValueError):
                self.classify(row, mark_headroom=(5, size+1000, 4, 1000))

    def test_order_links_scope_and_history_are_not_global_ordinals(self):
        first = self.append("admit-buy", "buy-a", "order-buy")
        self.append("observe-mark", "mark-a")
        row = self.make("settle-buy", "fill-a", "order-buy", "buy-a")
        for bad in (replace(row, admission="mark-a"), replace(row, order="other"),
                    replace(row, session_revision=3), replace(row, policy_revision=4),
                    replace(row, scope=("portfolio", "authority", "epoch", "next"))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.classify(replace(bad, request_digest=_request_digest_v2(bad)))
        self.assertEqual(self.classify(row), ("FRESH_CANDIDATE", row))
        altered = replace(first, expected=digest(999))
        self.history = (replace(altered, request_digest=_request_digest_v2(altered)),
                        self.history[1])
        with self.assertRaises(ValueError):
            self.classify(row)

 
    def test_admission_cannot_strand_linked_settlement_at_history_ceiling(self):
        buy = self.make("admit-buy", "buy-a", "order-buy")
        bound = _settlement_wire_bound(buy)
        size = _wire_size(buy)
        with patch("alphora._receipt_transition_v2._MAX_HISTORY", 1):
            with self.assertRaises(ValueError):
                self.classify(buy, mark_headroom=(1, size + bound, 0, 0))
        with patch("alphora._receipt_transition_v2._MAX_HISTORY", 2):
            for budget in ((1, size + bound, 0, 0),
                           (2, size + bound - 1, 0, 0)):
                with self.subTest(budget=budget), self.assertRaises(ValueError):
                    self.classify(buy, mark_headroom=budget)
            self.assertEqual(self.classify(buy, mark_headroom=(2, size + bound, 0, 0)),
                             ("FRESH_CANDIDATE", buy))
            self.history = (buy,)
            fill = self.make("settle-buy", "X" * 128, "order-buy", "buy-a")
            mark = self.make("observe-mark", "mark-a")
            sell = self.make("admit-sell", "sell-a", "order-sell")
            for row in (mark, sell):
                with self.assertRaises(ValueError):
                    self.classify(row, mark_headroom=(1, bound, 1, bound))
            for budget in ((1, bound, 0, 0), (1, bound, 1, bound - 1)):
                with self.assertRaises(ValueError):
                    self.classify(fill, mark_headroom=budget)
            self.assertEqual(self.classify(fill, mark_headroom=(1, bound, 1, bound)),
                             ("FRESH_CANDIDATE", fill))
            self.history += (fill,)
            self.assertEqual(self.classify(fill, mark_headroom=None),
                             ("HISTORICAL_READ_ONLY", fill))

    def test_competing_admissions_preserve_existing_obligation(self):
        buy = self.make("admit-buy", "buy-a", "order-buy")
        self.history = (buy,)
        bound = _settlement_wire_bound(buy)
        sell = self.make("admit-sell", "sell-a", "order-sell")
        required = _wire_size(sell) + _settlement_wire_bound(sell)
        with patch("alphora._receipt_transition_v2._MAX_HISTORY", 4):
            for budget in ((2, bound + required, 1, bound),
                           (3, bound + required - 1, 1, bound)):
                with self.assertRaises(ValueError):
                    self.classify(sell, mark_headroom=budget)
            self.assertEqual(self.classify(sell, mark_headroom=(3, bound + required, 1, bound)),
                             ("FRESH_CANDIDATE", sell))

    def test_request_digest_binds_instance_and_economic_evidence(self):
        first = self.append("observe-mark", "mark-a")
        second = self.make("observe-mark", "mark-b")
        self.assertNotEqual(first.request_digest, second.request_digest)
        with self.assertRaises(ValueError):
            self.classify(replace(second, request_digest=first.request_digest))
        for changed in (
            replace(second, instance="other"),
            replace(second, expected=digest(999)),
            replace(second, session_revision=4),
            replace(second, policy_revision=4),
            replace(second, scope=("other", *self.scope[1:])),
        ):
            self.assertNotEqual(_request_digest_v2(changed), second.request_digest)
            with self.assertRaises(ValueError):
                self.classify(changed)
        self.assertEqual(self.classify(second), ("FRESH_CANDIDATE", second))
        conflict = replace(first, expected=digest(999))
        conflict = replace(conflict, request_digest=_request_digest_v2(conflict))
        with self.assertRaises(ValueError):
            self.classify(conflict)
        self.assertEqual(self.classify(first), ("HISTORICAL_READ_ONLY", first))

    def test_request_digest_binds_settlement_order_and_admission(self):
        self.append("admit-buy", "buy-a", "order-buy")
        fill = self.make("settle-buy", "fill-a", "order-buy", "buy-a")
        for changed in (
            replace(fill, order="different"),
            replace(fill, admission="different"),
            replace(fill, economic_expected=digest(999)),
            replace(fill, successor=3),
        ):
            self.assertNotEqual(_request_digest_v2(changed), fill.request_digest)
            with self.assertRaises(ValueError):
                self.classify(changed)
        self.assertEqual(self.classify(fill), ("FRESH_CANDIDATE", fill))


    def test_existing_pinned_prearm_with_receipt_history_and_logical_ceiling(self):
        """Synthetic catalog; real existing registry guard, NOT a V2 migration."""
        from contextlib import closing
        from dataclasses import astuple
        import json
        from pathlib import Path
        import sqlite3
        import tempfile

        from alphora._financial_operation_registry import (
            _OPERATION_DDL, _prearm_pinned_operation, _publish_pinned_loss,
        )
        from alphora._financial_preflight import (
            _catalog, _financial_state_commitment_locked,
        )
        from alphora._independent_veto_prepare import _REGISTERED_DDL

        def payload(row):
            return json.dumps(astuple(row), ensure_ascii=True, separators=(",", ":"))

        for journal in ("DELETE", "WAL"):
            for scenario in ("original", "resealed", "logical-exhaustion"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as tmp):
                    self.history = ()
                    self.append("admit-buy", "buy-a", "order-buy")
                    mark = self.append("observe-mark", "mark-a")
                    self.append("settle-buy", "fill-a", "order-buy", "buy-a")
                    candidate = self.make("observe-mark", "mark-next")
                    original = self.history
                    altered = replace(mark, instance="substituted")
                    altered = replace(altered, request_digest=_request_digest_v2(altered))
                    root = Path(tmp).resolve()
                    registry, authority, store = (
                        root / n for n in ("registry.db", "authority.db", "financial.db"))
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES "
                                   "(1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        db.execute("CREATE TABLE receipt_fixture("
                                   "revision INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
                        db.execute("CREATE TABLE economic_fixture(value TEXT NOT NULL)")
                        db.execute("INSERT INTO economic_fixture VALUES (?)",
                                   (original[-1].economic_expected,))
                        db.executemany("INSERT INTO receipt_fixture VALUES (?,?)",
                                       [(row.successor, payload(row)) for row in original])
                        db.execute("BEGIN IMMEDIATE")
                        catalog = _catalog(db)
                        prior = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                    info = store.stat()
                    expected = (1, "portfolio", "authority", str(authority), "epoch",
                                None, str(store), info.st_dev, info.st_ino, len(original),
                                prior, None, None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   expected)
                        db.commit()
                    if scenario == "resealed":
                        # Replace only history on a cold connection. Never
                        # reconstruct the original independent pin from it.
                        with closing(sqlite3.connect(store, isolation_level=None)) as db:
                            db.execute("UPDATE receipt_fixture SET payload=? WHERE revision=?",
                                       (payload(altered), mark.successor))
                        self.history = (original[0], altered, original[2])
                    self.assertEqual(self.classify(candidate), ("FRESH_CANDIDATE", candidate))
                    args = dict(expected_row=expected, expected_catalog=catalog,
                                operation="mark-next")
                    if scenario == "logical-exhaustion":
                        # Structural exhaustion only, NOT SQLITE_FULL or
                        # proof of disk capacity or actual observed LOSS.
                        with patch("alphora._receipt_transition_v2._MAX_HISTORY", len(original)):
                            with self.assertRaises(ValueError):
                                self.classify(candidate)
                            _publish_pinned_loss(registry, expected_row=expected, token="loss")
                        expected_after = expected[:5] + ("loss",) + expected[6:]
                    else:
                        expected_after = expected[:11] + ("mark-next", None, 0)
                        if scenario == "resealed":
                            with self.assertRaises(ValueError):
                                _prearm_pinned_operation(registry, **args)
                        else:
                            self.assertEqual(_prearm_pinned_operation(registry, **args),
                                             expected_after)
                    # No retry clears PENDING or LOSS.
                    with self.assertRaises(ValueError):
                        _prearm_pinned_operation(registry, **args)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         expected_after)
                    with closing(sqlite3.connect(authority)) as db:
                        state = db.execute("SELECT * FROM veto_prepare_v2").fetchone()
                        if scenario == "logical-exhaustion":
                            self.assertIn("loss", state)
                            self.assertNotIn("CLEAR", state)
                        else:
                            self.assertIn("CLEAR", state)
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        self.assertEqual(db.execute("SELECT value FROM economic_fixture").fetchall(),
                                         [(original[-1].economic_expected,)])
                        self.assertEqual(db.execute(
                            "SELECT revision, payload FROM receipt_fixture ORDER BY revision").fetchall(),
                            [(row.successor, payload(row)) for row in self.history])
                        db.execute("BEGIN IMMEDIATE")
                        after = _financial_state_commitment_locked(db, catalog)
                        db.execute("ROLLBACK")
                        if scenario == "resealed":
                            self.assertNotEqual(after, prior)
                        else:
                            self.assertEqual(after, prior)


if __name__ == "__main__":
    unittest.main()
