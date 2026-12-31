"""Structural contract tests, not operational rollover or authenticated recovery."""
from dataclasses import astuple, replace
import hashlib
import json
import unittest

from alphora._receipt_transition_v2 import (
    _ReceiptV2, _request_digest_v2, _wire_size, _settlement_wire_bound,
)
from alphora._session_segment_history import (
    _SessionBoundaryV3, _verify_segment_history, _verify_segment_append_capacity,
)


def digest(n):
    return f"{n:064x}"


class SegmentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.scope = ("portfolio", "authority", "epoch", "2026-12-29")
        self.next_scope = (*self.scope[:3], "2026-12-30")
        self.origin = digest(90)
        self.first = self.receipt(self.scope, 1, 1, "admit-buy", "buy", 1, 2, 10, 11,
                                  order="order-a")
        self.second = self.receipt(self.scope, 1, 2, "settle-buy", "settle", 2, 3, 11, 12,
                                   order="order-a", admission="buy")
        self.boundary = _SessionBoundaryV3(
            3, "roll", self.scope[3], self.next_scope[3], 1, 2, 1,
            digest(3), digest(4), digest(12), digest(13),
            digest(80), digest(81), self.origin)
        self.last = self.receipt(self.next_scope, 2, 4, "observe-mark", "mark", 4, 5, 13, 13)
        self.history = (self.first, self.second, self.boundary, self.last)
        self.pin = self.chain(self.history)

    def receipt(self, scope, revision, successor, kind, instance, prior, expected,
                ep, ee, order=None, admission=None):
        row = _ReceiptV2(scope, revision, 1, successor, kind, instance, digest(0),
                         digest(prior), digest(expected), digest(ep), digest(ee),
                         order, admission)
        return replace(row, request_digest=_request_digest_v2(row))

    def chain(self, history):
        # Independent reference framing, not a production pin source.
        def frame(payload):
            return hashlib.sha256(json.dumps(
                payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False
            ).encode("ascii")).hexdigest()
        head = frame(("alphora-segment-genesis-v3", self.scope, 1, 1,
                      digest(1), digest(10), self.origin))
        for row in history:
            tag = "observation-or-order-v2" if type(row) is _ReceiptV2 else "boundary-v3"
            head = frame(("alphora-segment-chain-v3", head, tag, astuple(row)))
        return head

    def verify(self, history, **overrides):
        args = dict(genesis_scope=self.scope, genesis_session_revision=1,
                    policy_revision=1, genesis=digest(1), economic_genesis=digest(10),
                    origin_history_receipt=self.origin, pinned_revision=4,
                    pinned_scope=self.next_scope, pinned_session_revision=2,
                    pinned_head=digest(5), pinned_economic_head=digest(13),
                    pinned_chain=self.pin)
        args.update(overrides)
        return _verify_segment_history(history, **args)

    def test_two_segments_preserve_v2_rows_and_validate_successor(self):
        self.assertEqual(self.verify(self.history),
                         (self.next_scope, 2, digest(5), digest(13), self.pin))
        self.assertEqual(self.history[:2], (self.first, self.second))

    def test_removed_reordered_or_duplicate_boundary_rejected(self):
        for rows in ((self.first, self.second, self.last),
                     (self.first, self.boundary, self.second, self.last),
                     (self.first, self.second, self.boundary, self.boundary)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.verify(rows)

    def test_boundary_with_unsettled_admission_rejected_even_with_new_pin(self):
        boundary = replace(self.boundary, successor=2, prior=digest(2),
                           economic_prior=digest(11))
        rows = (self.first, boundary)
        with self.assertRaises(ValueError):
            self.verify(rows, pinned_revision=2, pinned_head=digest(4),
                        pinned_chain=self.chain(rows))

    def test_rehashed_invalid_boundary_rejected(self):
        for changes in (dict(previous_session_revision=0), dict(next_session_revision=3),
                        dict(next_session=self.scope[3]), dict(policy_revision=2),
                        dict(origin_history_receipt=digest(91)), dict(instance="buy"),
                        dict(prior=digest(99)), dict(economic_prior=digest(99))):
            with self.subTest(changes=changes):
                rows = (self.first, self.second, replace(self.boundary, **changes), self.last)
                with self.assertRaises(ValueError):
                    self.verify(rows, pinned_chain=self.chain(rows))

    def test_changed_opening_evidence_or_history_pin_rejected(self):
        rows = (self.first, self.second, replace(self.boundary, opening_evidence=digest(82)),
                self.last)
        with self.assertRaises(ValueError):
            self.verify(rows)
        with self.assertRaises(ValueError):
            self.verify(self.history, pinned_chain=digest(0))
        with self.assertRaises(ValueError):
            self.verify(self.history, pinned_session_revision=1)

    def test_new_session_fill_cannot_link_old_admission(self):
        invalid = self.receipt(self.next_scope, 2, 4, "settle-buy", "new-fill",
                               4, 5, 13, 14, order="order-a", admission="buy")
        rows = (*self.history[:3], invalid)
        with self.assertRaises(ValueError):
            self.verify(rows, pinned_economic_head=digest(14), pinned_chain=self.chain(rows))


    def test_successor_buy_sell_and_third_session(self):
        buy = self.receipt(self.next_scope, 2, 5, "admit-buy", "buy-b",
                           5, 6, 13, 14, order="order-b")
        bought = self.receipt(self.next_scope, 2, 6, "settle-buy", "fill-b",
                              6, 7, 14, 15, order="order-b", admission="buy-b")
        sell = self.receipt(self.next_scope, 2, 7, "admit-sell", "sell-c",
                            7, 8, 15, 16, order="order-c")
        sold = self.receipt(self.next_scope, 2, 8, "settle-sell", "fill-c",
                            8, 9, 16, 17, order="order-c", admission="sell-c")
        third = (*self.scope[:3], "2026-12-31")
        boundary = _SessionBoundaryV3(9, "roll-2", self.next_scope[3], third[3],
                                      2, 3, 1, digest(9), digest(10),
                                      digest(17), digest(18), digest(83),
                                      digest(84), self.origin)
        rows = (*self.history, buy, bought, sell, sold, boundary)
        self.assertEqual(self.verify(rows, pinned_revision=9, pinned_scope=third,
                         pinned_session_revision=3, pinned_head=digest(10),
                         pinned_economic_head=digest(18), pinned_chain=self.chain(rows))[:4],
                         (third, 3, digest(10), digest(18)))
        reused = replace(buy, order="order-a")
        reused = replace(reused, request_digest=_request_digest_v2(reused))
        invalid = (*self.history, reused)
        with self.assertRaises(ValueError):
            self.verify(invalid, pinned_revision=5, pinned_head=digest(6),
                        pinned_economic_head=digest(14), pinned_chain=self.chain(invalid))

    def capacity(self, history, candidate, rows, wire, **overrides):
        successor = (*history, candidate)
        args = dict(genesis_scope=self.scope, genesis_session_revision=1,
                    policy_revision=1, genesis=digest(1), economic_genesis=digest(10),
                    origin_history_receipt=self.origin, pinned_revision=len(successor),
                    pinned_scope=self.next_scope, pinned_session_revision=2,
                    pinned_head=candidate.expected,
                    pinned_economic_head=candidate.economic_expected,
                    pinned_chain=self.chain(successor), available_rows=rows,
                    available_wire_bytes=wire, emergency_rows=1, emergency_wire_bytes=100)
        args.update(overrides)
        return _verify_segment_append_capacity(history, candidate, **args)

    def test_boundary_reserves_emergency_capacity(self):
        wire = 8 + len(json.dumps(("session-boundary-v3", astuple(self.boundary)),
                                  ensure_ascii=True, separators=(",", ":"),
                                  allow_nan=False).encode("ascii"))
        self.capacity(self.history[:2], self.boundary, 2, wire + 100)
        for rows, size in ((1, wire + 100), (2, wire + 99)):
            with self.assertRaises(ValueError):
                self.capacity(self.history[:2], self.boundary, rows, size)
        with self.assertRaises(ValueError):
            self.capacity(self.history[:2], self.boundary, 2, wire + 100,
                          emergency_rows=0)

    def test_successor_admission_and_settlement_preserve_headroom(self):
        buy = self.receipt(self.next_scope, 2, 5, "admit-buy", "buy-b",
                           5, 6, 13, 14, order="order-b")
        fill = self.receipt(self.next_scope, 2, 6, "settle-buy", "fill-b",
                            6, 7, 14, 15, order="order-b", admission="buy-b")
        wire = _wire_size(buy) + _settlement_wire_bound(buy) + 100
        self.capacity(self.history, buy, 3, wire)
        for rows, size in ((2, wire), (3, wire - 1)):
            with self.assertRaises(ValueError):
                self.capacity(self.history, buy, rows, size)
        self.capacity((*self.history, buy), fill, 2, _wire_size(fill) + 100)
        with self.assertRaises(ValueError):
            self.capacity((*self.history, buy), fill, 1, _wire_size(fill) + 100)
        observe = self.receipt(self.next_scope, 2, 6, "observe-mark", "obs",
                               6, 8, 14, 14)
        with self.assertRaises(ValueError):
            self.capacity((*self.history, buy), observe, 2,
                          _wire_size(observe) + _settlement_wire_bound(buy) + 100)
