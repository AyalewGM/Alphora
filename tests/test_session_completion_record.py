"""Completion candidate format tests; no financial receipt validation."""
from dataclasses import replace
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alphora.session_authority_contract import MAX_AUTHORITY_GENERATION

from alphora.session_authority import OfflineIntentAuthority
from alphora.session_completion_record import (
    CompletionRecordCandidate, MAX_COMPLETION_RECORD_BYTES,
    MAX_COMPLETION_AUTHORITY_SEQUENCE, check_offline_completion_candidate,
    check_offline_completion_gap)
from alphora.session_writer_fence import SessionWriterFence


class CompletionRecordCandidateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.journal = sqlite3.connect(root / "journal.db")
        self.authority = sqlite3.connect(root / "authority.db")
        for db in (self.journal, self.authority):
            self.addCleanup(db.close)
            db.execute("PRAGMA synchronous=FULL")
        self.fence = SessionWriterFence(
            self.journal, session_id="2026-11-30", genesis_receipt="a"*64)
        self.fence.bootstrap()
        genesis = self.fence.candidate_anchor()
        self.store = OfflineIntentAuthority(self.authority)
        initial = self.store.enroll(genesis, self.journal)
        witness, claim = self.store.reserve_claim(
            initial, genesis, self.journal, work_id="b"*64,
            command_receipt="c"*64)
        self.store.reconcile_local(witness, self.journal)
        draining = self.store.propose_draining(witness)
        self.store.begin_draining(witness, draining)
        evidence = "d"*64  # fixture, deliberately not trusted evidence
        after = self.fence.propose_anchored_append(
            claim.successor, action="COMPLETE", work_id=claim.work_id,
            receipt=evidence)
        self.record = CompletionRecordCandidate(
            "e"*64, 1, 3, draining, claim, after, evidence)

    def test_exact_roundtrip_and_no_authority_or_journal_mutation(self):
        before = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()
        anchor = self.fence.candidate_anchor()
        encoded = self.record.canonical_bytes()
        replay = CompletionRecordCandidate.from_canonical_bytes(encoded)
        self.assertEqual(replay, self.record)
        self.assertEqual(replay.comparison_digest(),
                         self.record.comparison_digest())
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
        self.assertEqual(self.fence.candidate_anchor(), anchor)
        self.assertEqual(self.fence.snapshot().pending, ("b"*64,))
        with self.assertRaisesRegex(ValueError, "AUTHORITY_DRAINING"):
            self.store.reserve_claim(
                replay.previous_witness, anchor, self.journal,
                work_id="f"*64, command_receipt="c"*64)

    def test_comparison_binds_every_identity_and_evidence_field(self):
        record = self.record
        candidates = [
            replace(record, account_digest="f"*64),
            replace(record, generation=2),
            replace(record, authority_sequence=4),
            replace(record, previous_witness="f"*64),
            replace(record, claim=replace(record.claim, work_id="f"*64)),
            replace(record, claim=replace(record.claim, receipt="f"*64)),
            replace(record, claim=replace(record.claim, predecessor=replace(
                record.claim.predecessor, history_digest="f"*64))),
            replace(record, claim=replace(record.claim, successor=replace(
                record.claim.successor, history_digest="f"*64))),
            replace(record, completed_anchor=replace(
                record.completed_anchor, history_digest="f"*64)),
            replace(record, settlement_evidence_digest="f"*64),
        ]
        digests = {item.comparison_digest() for item in [record, *candidates]}
        self.assertEqual(len(digests), 11)
        # A well-formed changed digest is NOT proof that the change is valid.

    def test_malformed_and_noncanonical_candidates_rejected(self):
        record = self.record
        for bad in (
            replace(record, generation=True),
            replace(record, authority_sequence=0),
            replace(record, account_digest="not a digest"),
            replace(record, previous_witness=None),
            replace(record, settlement_evidence_digest="D"*64),
            replace(record, claim=replace(record.claim, action="COMPLETE")),
            replace(record, completed_anchor=record.claim.successor),
            replace(record, completed_anchor=replace(
                record.completed_anchor, session_id="2026-12-01")),
            replace(record, completed_anchor=replace(
                record.completed_anchor, genesis_receipt="f"*64)),
            replace(record, completed_anchor=replace(
                record.completed_anchor,
                history_digest=record.claim.predecessor.history_digest)),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bad.canonical_bytes()
        raw = record.canonical_bytes()
        wrong_domain = json.loads(raw)
        wrong_domain[0] = "wrong-domain"
        for invalid in (raw + b" ", raw.decode("ascii"), b"[]",
                        b"null", b"\\xff", json.dumps(wrong_domain).encode("ascii")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                CompletionRecordCandidate.from_canonical_bytes(invalid)


    def test_completion_storage_identity_and_wire_bounds(self):
        record = self.record
        for generation in (1, MAX_AUTHORITY_GENERATION):
            for sequence in (1, 4, MAX_COMPLETION_AUTHORITY_SEQUENCE):
                candidate = replace(record, generation=generation,
                                    authority_sequence=sequence)
                raw = candidate.canonical_bytes()
                self.assertLess(len(raw), MAX_COMPLETION_RECORD_BYTES)
                self.assertEqual(
                    CompletionRecordCandidate.from_canonical_bytes(raw), candidate)
        invalid = (0, -1, 1 << 63, 10**100, True, 1.0, "1", None)
        before = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()
        anchor = self.fence.candidate_anchor()
        for field, index, context in (
                ("generation", 2, "expected_generation"),
                ("authority_sequence", 3, "expected_authority_sequence")):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    candidate = replace(record, **{field: value})
                    with self.assertRaises(ValueError):
                        candidate.canonical_bytes()
                    raw = json.loads(record.canonical_bytes())
                    raw[index] = value
                    with self.assertRaises(ValueError):
                        CompletionRecordCandidate.from_canonical_bytes(
                            json.dumps(raw, separators=(",", ":")).encode("ascii"))
                    with self.assertRaises(ValueError):
                        self._check(candidate, **{context: value})
                    with self.assertRaisesRegex(ValueError, "CONTEXT_MISMATCH"):
                        self._check(record, **{context: value})
        # Journal revision is a distinct SQLite integer, not an authority
        # sequence. Preserve valid large revisions while rejecting overflow.
        max_rev = (1 << 63) - 1
        for revision in (max_rev, max_rev + 1):
            candidate = replace(
                record, claim=replace(
                    record.claim,
                    predecessor=replace(record.claim.predecessor,
                                        revision=revision-2),
                    successor=replace(record.claim.successor,
                                      revision=revision-1)),
                completed_anchor=replace(record.completed_anchor,
                                         revision=revision))
            if revision == max_rev:
                self.assertEqual(CompletionRecordCandidate.from_canonical_bytes(
                    candidate.canonical_bytes()), candidate)
            else:
                with self.assertRaises(ValueError):
                    candidate.canonical_bytes()
        # The size/type guard must run before JSON parsing.
        with patch("alphora.session_completion_record.json.loads") as parse:
            for raw in (b"", b" " * (MAX_COMPLETION_RECORD_BYTES + 1),
                        bytearray(record.canonical_bytes())):
                with self.assertRaises(ValueError):
                    CompletionRecordCandidate.from_canonical_bytes(raw)
            parse.assert_not_called()
        with self.assertRaises(ValueError):
            CompletionRecordCandidate.from_canonical_bytes(
                record.canonical_bytes().ljust(MAX_COMPLETION_RECORD_BYTES))
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
        self.assertEqual(self.fence.candidate_anchor(), anchor)

    def _check(self, candidate, **overrides):
        expected = dict(expected_account_digest="e"*64, expected_generation=1,
                        expected_authority_sequence=3,
                        expected_witness=self.record.previous_witness)
        expected.update(overrides)
        return check_offline_completion_candidate(
            candidate, self.store, self.journal, **expected)

    def test_preflight_matches_pending_and_recomputes_exact_successor(self):
        before = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()
        anchor = self.fence.candidate_anchor()
        self.assertIsNone(self._check(self.record))
        for bad, error in (
            (replace(self.record, account_digest="f"*64), "CONTEXT_MISMATCH"),
            (replace(self.record, generation=2), "CONTEXT_MISMATCH"),
            (replace(self.record, authority_sequence=4), "CONTEXT_MISMATCH"),
            (replace(self.record, claim=replace(
                self.record.claim, receipt="f"*64)), "PENDING_MISMATCH"),
            (replace(self.record, settlement_evidence_digest="f"*64),
             "SUCCESSOR_MISMATCH"),
            (replace(self.record, completed_anchor=replace(
                self.record.completed_anchor, history_digest="f"*64)),
             "SUCCESSOR_MISMATCH"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self._check(bad)
        with self.assertRaisesRegex(ValueError, "CONTEXT_MISMATCH"):
            self._check(self.record, expected_generation=True)
        stale = replace(self.record, previous_witness="f"*64)
        with self.assertRaisesRegex(ValueError, "AUTHORITY_WITNESS_MISMATCH"):
            self._check(stale, expected_witness="f"*64)
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
        self.assertEqual(self.fence.candidate_anchor(), anchor)
        self.assertEqual(self.fence.snapshot().pending, ("b"*64,))
        with self.assertRaisesRegex(ValueError, "AUTHORITY_DRAINING"):
            self.store.reserve_claim(
                self.record.previous_witness, anchor, self.journal,
                work_id="f"*64, command_receipt="c"*64)

    def test_preflight_rejects_already_advanced_journal_without_clearing_pending(self):
        # Direct test-only append simulates the interrupted completion gap;
        # this is not an authority-approved completion or settlement.
        self.fence.reconcile_anchored_append(
            self.record.claim.successor, self.record.completed_anchor,
            action="COMPLETE", work_id=self.record.claim.work_id,
            receipt=self.record.settlement_evidence_digest)
        before = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()
        with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
            self._check(self.record)
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
        self.assertEqual(self.fence.candidate_anchor(), self.record.completed_anchor)


    def test_completion_gap_read_only_exact_match_and_rejects_wrong_history(self):
        record = self.record
        def check(candidate, **overrides):
            context = dict(expected_account_digest="e"*64,
                           expected_generation=1,
                           expected_authority_sequence=3,
                           expected_witness=record.previous_witness)
            context.update(overrides)
            return check_offline_completion_gap(
                candidate, self.store, self.journal, **context)

        before = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()
        with self.assertRaisesRegex(ValueError, "GAP_ANCHOR_MISMATCH"):
            check(record)
        self.assertEqual(self.fence.candidate_anchor(), record.claim.successor)
        self.fence.reconcile_anchored_append(
            record.claim.successor, record.completed_anchor,
            action="COMPLETE", work_id=record.claim.work_id,
            receipt=record.settlement_evidence_digest)
        for _ in range(2):
            self.assertIsNone(check(record))
        with self.assertRaisesRegex(ValueError, "GAP_TRANSITION_MISMATCH"):
            check(replace(record, settlement_evidence_digest="f"*64))
        with self.assertRaisesRegex(ValueError, "GAP_ANCHOR_MISMATCH"):
            check(replace(record, completed_anchor=replace(
                record.completed_anchor, history_digest="f"*64)))
        with self.assertRaisesRegex(ValueError, "PENDING_MISMATCH"):
            check(replace(record, claim=replace(record.claim, receipt="f"*64)))
        with self.assertRaisesRegex(ValueError, "CONTEXT_MISMATCH"):
            check(record, expected_generation=2)
        stale = replace(record, previous_witness="f"*64)
        with self.assertRaisesRegex(ValueError, "AUTHORITY_WITNESS_MISMATCH"):
            check(stale, expected_witness="f"*64)
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
        self.assertEqual(self.fence.candidate_anchor(), record.completed_anchor)
        with self.assertRaisesRegex(ValueError, "AUTHORITY_DRAINING"):
            self.store.reserve_claim(
                record.previous_witness, record.claim.predecessor,
                self.journal, work_id="f"*64, command_receipt="c"*64)
        # Even a structurally valid later history is not the retained cut.
        self.fence.claim("f"*64, "c"*64,
                         expected_revision=record.completed_anchor.revision)
        with self.assertRaisesRegex(ValueError, "GAP_ANCHOR_MISMATCH"):
            check(record)
        self.assertEqual(self.authority.execute(
            "SELECT payload FROM session_authority").fetchone(), before)
