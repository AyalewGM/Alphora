"""Offline transcript vectors; not service, authentication or admission tests."""
from dataclasses import replace
import sqlite3
import tempfile
from pathlib import Path
import unittest

from alphora.session_authority import PendingIntent
from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, compare_current_read,
)
from alphora.session_authority_exchange import (
    AuthorityExchangeRequest, committed_receipt_bytes,
    compare_committed_receipt,
)
from alphora.session_writer_fence import SessionWriterFence


class AuthorityExchangeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = sqlite3.connect(Path(tmp.name) / "journal.db")
        self.addCleanup(db.close)
        fence = SessionWriterFence(db, session_id="2026-11-30",
                                   genesis_receipt="a"*64)
        fence.bootstrap()
        genesis = fence.candidate_anchor()
        successor = fence.propose_anchored_append(
            genesis, action="CLAIM", work_id="b"*64, receipt="c"*64)
        initial = AuthorityStateCandidate("d"*64, 7, 1, genesis)
        intent = PendingIntent(genesis, successor, "CLAIM", "b"*64, "c"*64)
        claimed = replace(initial, sequence=2, pending=intent)
        self.claim = AuthorityCASProposal(initial, claimed, "b"*64, "CLAIM")
        self.drain = AuthorityCASProposal(
            claimed, replace(claimed, sequence=3, draining=True), "e"*64,
            "DRAIN")
        self.request = AuthorityExchangeRequest("1"*64, "2"*64, "3"*64,
                                                "4"*64, self.claim)

    def test_receipt_binds_exact_request_and_identity(self):
        receipt = committed_receipt_bytes(self.request)
        self.assertIsNone(compare_committed_receipt(self.request, receipt))
        self.assertEqual(receipt, committed_receipt_bytes(replace(self.request)))
        variants = (
            replace(self.request, authority_id="5"*64),
            replace(self.request, enrollment_digest="5"*64),
            replace(self.request, principal_digest="5"*64),
            replace(self.request, challenge="5"*64),
            replace(self.request, proposal=self.drain),
            replace(self.request, proposal=replace(
                self.claim,
                expected=replace(self.claim.expected, generation=8),
                successor=replace(self.claim.successor, generation=8))),
            replace(self.request, proposal=replace(
                self.claim,
                expected=replace(self.claim.expected, account_digest="5"*64),
                successor=replace(self.claim.successor, account_digest="5"*64))),
        )
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertNotEqual(self.request.request_digest(),
                                    variant.request_digest())
                with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
                    compare_committed_receipt(variant, receipt)
        for invalid in (None, receipt + b" ", receipt.decode("ascii"),
                        bytearray(receipt)):
            with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
                compare_committed_receipt(self.request, invalid)

    def test_historical_receipt_is_not_fresh_current_read(self):
        old = committed_receipt_bytes(self.request)
        next_request = replace(self.request, challenge="5"*64,
                               proposal=self.drain)
        new = committed_receipt_bytes(next_request)
        # A historical exact retry still compares equal; this does not prove
        # freshness. Neither receipt may substitute for a current read.
        self.assertIsNone(compare_committed_receipt(self.request, old))
        self.assertIsNone(compare_committed_receipt(next_request, new))
        for receipt in (old, new):
            with self.assertRaisesRegex(ValueError, "CURRENT_READ_MISMATCH"):
                compare_current_read(self.drain.successor, "6"*64, receipt)
        with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
            compare_committed_receipt(next_request, old)

    def test_malformed_identity_and_unsupported_complete_rejected(self):
        for field in ("authority_id", "enrollment_digest", "principal_digest",
                      "challenge"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                committed_receipt_bytes(replace(self.request, **{field: ""}))
        with self.assertRaises(ValueError):
            committed_receipt_bytes(replace(
                self.request, proposal=replace(self.claim, action="COMPLETE")))
