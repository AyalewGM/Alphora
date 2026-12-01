"""Offline transcript vectors; not service, authentication or admission tests."""
from dataclasses import replace
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest

from alphora.session_authority import PendingIntent
from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, compare_current_read,
    current_read_challenge_bytes, decode_cas_proposal,
    MAX_AUTHORITY_GENERATION, valid_authority_generation,
)
from alphora.session_authority_exchange import (
    AuthorityExchangeRequest, committed_receipt_bytes,
    compare_committed_receipt, AuthorityCurrentReadRequest,
    current_state_receipt_bytes, compare_current_state_receipt,
    decode_exchange_request, decode_current_read_request,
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


    def test_current_state_receipt_binds_enrollment_and_read_scope(self):
        before, after = self.claim.expected, self.claim.successor
        request = AuthorityCurrentReadRequest("1"*64, "2"*64, "3"*64,
                                              "4"*64, before.account_digest,
                                              before.generation)
        receipt = current_state_receipt_bytes(request, before)
        self.assertIsNone(compare_current_state_receipt(request, before, receipt))
        for field in ("authority_id", "enrollment_digest", "principal_digest",
                      "challenge"):
            variant = replace(request, **{field: "f"*64})
            with self.subTest(field=field):
                self.assertNotEqual(current_state_receipt_bytes(variant, before),
                                    receipt)
                with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
                    compare_current_state_receipt(variant, before, receipt)
        for variant in (replace(request, account_digest="f"*64),
                        replace(request, generation=8)):
            with self.assertRaisesRegex(ValueError, "CURRENT_READ_SCOPE"):
                current_state_receipt_bytes(variant, before)
        for bad_generation in (True, 0, -1, "7"):
            with self.assertRaisesRegex(ValueError, "CURRENT_READ_GENERATION"):
                replace(request, generation=bad_generation).canonical_bytes()
        for wrong in (receipt + b" ", None, receipt.decode("ascii"),
                      committed_receipt_bytes(self.request),
                      current_read_challenge_bytes(before, request.challenge)):
            with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
                compare_current_state_receipt(request, before, wrong)
        newer_receipt = current_state_receipt_bytes(request, after)
        with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
            compare_current_state_receipt(request, after, receipt)
        with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
            compare_current_state_receipt(request, before, newer_receipt)
        self.assertIsNone(compare_current_state_receipt(request, after,
                                                        newer_receipt))


    def test_provider_wire_decoding_is_canonical_and_domain_separated(self):
        read = AuthorityCurrentReadRequest(
            "1"*64, "2"*64, "3"*64, "4"*64,
            self.claim.expected.account_digest, self.claim.expected.generation)
        for request in (self.request, replace(self.request, proposal=self.drain)):
            payload = request.canonical_bytes()
            self.assertEqual(decode_exchange_request(payload), request)
            self.assertEqual(decode_exchange_request(payload).request_digest(),
                             request.request_digest())
        self.assertEqual(decode_current_read_request(read.canonical_bytes()), read)
        for decoder, payload, other, limit in (
            (decode_exchange_request, self.request.canonical_bytes(),
             read.canonical_bytes(), 8192),
            (decode_current_read_request, read.canonical_bytes(),
             self.request.canonical_bytes(), 1024),
        ):
            alternate = json.dumps(json.loads(payload)).encode("ascii")
            for invalid in (None, b"", payload.decode("ascii"), bytearray(payload),
                            payload + b" ", alternate, other,
                            committed_receipt_bytes(self.request),
                            current_state_receipt_bytes(read, self.claim.expected),
                            b"[" * 1000 + b"]" * 1000, b"x" * (limit + 1),
                            b"{}", b"\xff", b"[]"):
                with self.subTest(decoder=decoder.__name__, invalid=repr(invalid)[:80]):
                    with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
                        decoder(invalid)

    def test_provider_wire_decoding_revalidates_nested_history_and_identity(self):
        def wire(value):
            return json.dumps(value, separators=(",", ":")).encode("ascii")

        payload = self.request.canonical_bytes()
        for i in range(1, 5):
            value = json.loads(payload)
            value[i] = ""
            with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
                decode_exchange_request(wire(value))
        value = json.loads(payload)
        value[5][3][4][3] = "f"*64
        with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
            decode_exchange_request(wire(value))
        value = json.loads(payload)
        value[5][2] = "COMPLETE"
        with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
            decode_exchange_request(wire(value))
        read = AuthorityCurrentReadRequest(
            "1"*64, "2"*64, "3"*64, "4"*64,
            self.claim.expected.account_digest, self.claim.expected.generation)
        for generation in (True, 0, -1, "7"):
            value = json.loads(read.canonical_bytes())
            value[-1] = generation
            with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
                decode_current_read_request(wire(value))

    def test_generation_storage_bounds_agree_for_state_cas_and_reader(self):
        # Pin the contract to signed BIGINT rather than a Python-only bound.
        self.assertEqual(MAX_AUTHORITY_GENERATION, 9223372036854775807)
        read = AuthorityCurrentReadRequest(
            "1"*64, "2"*64, "3"*64, "4"*64,
            self.claim.expected.account_digest, self.claim.expected.generation)

        def with_generation(proposal, generation):
            return replace(proposal,
                           expected=replace(proposal.expected, generation=generation),
                           successor=replace(proposal.successor, generation=generation))

        for generation in (1, MAX_AUTHORITY_GENERATION):
            self.assertTrue(valid_authority_generation(generation))
            for proposal in (self.claim, self.drain):
                exact = with_generation(proposal, generation)
                request = replace(self.request, proposal=exact)
                self.assertEqual(decode_cas_proposal(exact.canonical_bytes()), exact)
                self.assertEqual(decode_exchange_request(request.canonical_bytes()),
                                 request)
            exact_read = replace(read, generation=generation)
            self.assertEqual(decode_current_read_request(exact_read.canonical_bytes()),
                             exact_read)
            state = replace(self.claim.expected, generation=generation)
            receipt = current_state_receipt_bytes(exact_read, state)
            self.assertIsNone(compare_current_state_receipt(exact_read, state, receipt))

        def wire(value):
            return json.dumps(value, separators=(",", ":")).encode("ascii")

        for generation in (0, -1, 1 << 63, 1 << 100, True, 1.0, "1", None):
            with self.subTest(generation=generation):
                self.assertFalse(valid_authority_generation(generation))
                state = replace(self.claim.expected, generation=generation)
                with self.assertRaisesRegex(ValueError, "STATE_INVALID"):
                    state.canonical_bytes()
                with self.assertRaisesRegex(ValueError, "CURRENT_READ_GENERATION"):
                    replace(read, generation=generation).canonical_bytes()
                for proposal in (self.claim, self.drain):
                    with self.assertRaisesRegex(ValueError, "STATE_INVALID"):
                        with_generation(proposal, generation).canonical_bytes()
                    # Change both generations, not just one: a relationally
                    # unrepresentable but internally consistent CAS is invalid.
                    raw = json.loads(proposal.canonical_bytes())
                    raw[3][2] = raw[4][2] = generation
                    with self.assertRaisesRegex(ValueError, "CONTRACT_WIRE_INVALID"):
                        decode_cas_proposal(wire(raw))
                    envelope = json.loads(replace(self.request, proposal=proposal)
                                          .canonical_bytes())
                    envelope[5] = raw
                    with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
                        decode_exchange_request(wire(envelope))
                raw_read = json.loads(read.canonical_bytes())
                raw_read[-1] = generation
                with self.assertRaisesRegex(ValueError, "EXCHANGE_WIRE_INVALID"):
                    decode_current_read_request(wire(raw_read))
