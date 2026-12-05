"""Contract-only tests; no external authority or runtime admission."""
from dataclasses import replace
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from alphora.session_authority import OfflineIntentAuthority, PendingIntent
from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, compare_current_read,
    current_read_challenge_bytes, decode_cas_proposal,
)
from alphora.session_writer_fence import SessionWriterFence


class AuthorityContractTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.journal = sqlite3.connect(root / "journal.db")
        self.db = sqlite3.connect(root / "authority.db")
        self.addCleanup(self.journal.close)
        self.addCleanup(self.db.close)
        fence = SessionWriterFence(self.journal, session_id="2026-11-30",
                                   genesis_receipt="a"*64)
        fence.bootstrap()
        genesis = fence.candidate_anchor()
        anchor = fence.propose_anchored_append(
            genesis, action="CLAIM", work_id="b"*64, receipt="c"*64)
        self.intent = PendingIntent(genesis, anchor, "CLAIM", "b"*64, "c"*64)
        self.initial = AuthorityStateCandidate("d"*64, 7, 1, genesis)
        self.claimed = replace(self.initial, sequence=2, pending=self.intent)
        self.drained = replace(self.claimed, sequence=3, draining=True)

    def test_exact_claim_and_drain_contract_matches_local_payload(self):
        authority = OfflineIntentAuthority(self.db)
        before = authority.enroll(self.initial.genesis, self.journal)
        self.assertEqual(self.initial.local_comparison_witness(), before)
        claim = AuthorityCASProposal(self.initial, self.claimed, "b"*64, "CLAIM")
        drain = AuthorityCASProposal(self.claimed, self.drained, "e"*64, "DRAIN")
        self.assertIn(b"b"*64, claim.canonical_bytes())
        self.assertIn(b"c"*64, drain.canonical_bytes())
        self.assertNotEqual(claim.comparison_digest(), drain.comparison_digest())
        witness, _ = authority.publish_claim(before, self.intent, self.journal)
        self.assertEqual(self.claimed.local_comparison_witness(), witness)
        proposed = authority.propose_draining(witness)
        self.assertEqual(self.drained.local_comparison_witness(), proposed)
        self.assertEqual(authority.begin_draining(witness, proposed), proposed)

    def test_conflicting_cas_and_invalid_state_are_rejected(self):
        bad = [
            AuthorityCASProposal(self.initial, self.claimed, "f"*64, "CLAIM"),
            AuthorityCASProposal(self.initial, replace(self.claimed, generation=8),
                                 "b"*64, "CLAIM"),
            AuthorityCASProposal(self.initial, replace(self.claimed, account_digest="f"*64),
                                 "b"*64, "CLAIM"),
            AuthorityCASProposal(self.claimed, self.drained, "b"*64, "DRAIN"),
            AuthorityCASProposal(self.claimed, replace(self.initial, sequence=2, draining=True),
                                 "e"*64, "DRAIN"),
            AuthorityCASProposal(self.drained, self.claimed, "e"*64, "DRAIN"),
            AuthorityCASProposal(self.claimed, self.initial, "b"*64, "COMPLETE"),
            AuthorityCASProposal(replace(self.initial, sequence=True), self.claimed,
                                 "b"*64, "CLAIM"),
            AuthorityCASProposal(self.initial, replace(self.claimed, sequence=3),
                                 "b"*64, "CLAIM"),
        ]
        for proposal in bad:
            with self.subTest(proposal=proposal), self.assertRaises(ValueError):
                proposal.canonical_bytes()

    def test_current_read_requires_exact_challenge_and_full_state(self):
        challenge = "1"*64
        exact = current_read_challenge_bytes(self.drained, challenge)
        self.assertIsNone(compare_current_read(self.drained, challenge, exact))
        conflicting_intent = replace(self.intent, receipt="f"*64)
        responses = [
            None, exact + b" ", exact.decode("ascii"),
            current_read_challenge_bytes(self.drained, "2"*64),
            current_read_challenge_bytes(self.claimed, challenge),
            current_read_challenge_bytes(replace(self.drained, generation=8), challenge),
            current_read_challenge_bytes(replace(self.drained, account_digest="f"*64), challenge),
            current_read_challenge_bytes(replace(self.drained, pending=conflicting_intent), challenge),
        ]
        for response in responses:
            with self.subTest(response=response), self.assertRaisesRegex(
                    ValueError, "CURRENT_READ_MISMATCH"):
                compare_current_read(self.drained, challenge, response)
        # An equal response is only a comparison; a caller can construct it.
        # No authentication or admission is implied by the None return.

    def test_shape_valid_but_forged_history_cannot_be_proposed(self):
        # Reconstruct genuine history from the actual writer fence.
        for state in (self.initial, self.claimed, self.drained):
            self.assertIsNone(state.validate_history())
        forged_genesis = replace(self.initial.genesis, history_digest="f"*64)
        forged_initial = replace(self.initial, genesis=forged_genesis)
        forged_drain = replace(forged_initial, sequence=2, draining=True)
        forged_successor = replace(self.intent.successor, history_digest="f"*64)
        forged_intent = replace(self.intent, successor=forged_successor)
        forged_claim = replace(self.claimed, pending=forged_intent)
        changed_receipt = replace(self.claimed,
                                  pending=replace(self.intent, receipt="f"*64))
        for before, after, operation, action, error in (
            (forged_initial, forged_drain, "e"*64, "DRAIN", "GENESIS_HISTORY"),
            (self.initial, forged_claim, "b"*64, "CLAIM", "CLAIM_HISTORY"),
            (self.initial, changed_receipt, "b"*64, "CLAIM", "CLAIM_HISTORY"),
            (forged_claim, replace(forged_claim, sequence=3, draining=True),
             "e"*64, "DRAIN", "CLAIM_HISTORY"),
        ):
            with self.subTest(action=action, error=error):
                before.canonical_bytes()
                after.canonical_bytes()
                with self.assertRaisesRegex(ValueError, error):
                    AuthorityCASProposal(before, after, operation,
                                         action).canonical_bytes()
        # Even matching bytes cannot validate a forged expected state.
        challenge = "1"*64
        with self.assertRaisesRegex(ValueError, "CLAIM_HISTORY"):
            compare_current_read(forged_claim, challenge,
                                 current_read_challenge_bytes(forged_claim,
                                                              challenge))


    def test_cas_wire_round_trip_and_reject_untrusted_payloads(self):
        claim = AuthorityCASProposal(self.initial, self.claimed, "b"*64, "CLAIM")
        drain = AuthorityCASProposal(self.claimed, self.drained, "e"*64, "DRAIN")
        for proposal in (claim, drain):
            payload = proposal.canonical_bytes()
            self.assertEqual(decode_cas_proposal(payload), proposal)
            self.assertEqual(decode_cas_proposal(payload).canonical_bytes(), payload)

        raw = claim.canonical_bytes()
        def mutate(edit):
            obj = json.loads(raw)
            edit(obj)
            return json.dumps(obj, separators=(",", ":")).encode("ascii")

        bad = [
            None, raw.decode("ascii"), bytearray(raw), b"",
            raw + b" ", b" " + raw, b"\xff", b"[" * 2000 + b"]" * 2000,
            b"[" * 4097, b"{}", b"null", raw[:-1],
            json.dumps(json.loads(raw)).encode("ascii"),
            mutate(lambda p: p.__setitem__(0, "alphora.unknown.v1")),
            mutate(lambda p: p.__setitem__(2, "COMPLETE")),
            mutate(lambda p: p[3].__setitem__(3, True)),
            mutate(lambda p: p[4].__setitem__(2, 8)),
            mutate(lambda p: p[4].__setitem__(6, 0)),
            mutate(lambda p: p[4][4].__setitem__(3, "f"*64)),
            mutate(lambda p: p[4][5].__setitem__(4, "f"*64)),
            mutate(lambda p: p[4][5][1].__setitem__(3, "f"*64)),
            mutate(lambda p: p[3].__setitem__(4, {"revision": 1})),
            mutate(lambda p: p[4][5].append("extra")),
            mutate(lambda p: p.append("extra")),
        ]
        for i, payload in enumerate(bad):
            with self.subTest(case=i), self.assertRaisesRegex(
                    ValueError, "AUTHORITY_CONTRACT_WIRE"):
                decode_cas_proposal(payload)
        # A valid decoded proposal is still only data, never proof of authority.
        self.assertEqual(decode_cas_proposal(raw), claim)
