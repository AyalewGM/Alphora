"""Offline comparison-contract regression only; no authority or runtime admission."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from alphora.session_authority import OfflineIntentAuthority, PendingIntent
from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, compare_current_read,
    current_read_challenge_bytes, decode_cas_proposal,
)
from alphora.session_combined_checkpoint import (
    CheckpointComponent, CombinedCheckpointIdentity, combined_checkpoint_digest,
)
from alphora.session_writer_fence import JournalAnchor, SessionWriterFence


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


class AuthorityComparisonTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal_path = Path(directory.name) / "journal.sqlite"
        self.authority_path = Path(directory.name) / "authority.sqlite"
        self.session = "2026-11-02"
        self.genesis_receipt = digest("synthetic genesis")
        # Independently computed synthetic fixture; not enrolled from a read.
        row = [1, self.session, "GENESIS", None, self.genesis_receipt]
        self.genesis = JournalAnchor(
            self.session, self.genesis_receipt, 1,
            hashlib.sha256(canonical(["alphora.session-writer-events.v1",
                                      [row]])).hexdigest(),
        )
        self.work = digest("work")
        self.receipt = digest("command")
        self.initial = AuthorityStateCandidate(digest("account"), 1, 1,
                                               self.genesis)
        with closing(self.connect(self.journal_path)) as journal:
            fence = self.fence(journal)
            fence.bootstrap()
            self.assertEqual(fence.candidate_anchor(), self.genesis)
            successor = fence.propose_anchored_append(
                self.genesis, action="CLAIM", work_id=self.work,
                receipt=self.receipt,
            )
            self.intent = PendingIntent(self.genesis, successor, "CLAIM",
                                        self.work, self.receipt)
            with closing(self.connect(self.authority_path)) as store:
                self.witness = OfflineIntentAuthority(store).enroll(
                    self.genesis, journal)
        self.pending = replace(self.initial, sequence=2, pending=self.intent)
        self.proposal = AuthorityCASProposal(self.initial, self.pending,
                                            self.work, "CLAIM")
        self.assertEqual(self.initial.local_comparison_witness(), self.witness)

    @staticmethod
    def connect(path):
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def fence(self, db):
        return SessionWriterFence(db, session_id=self.session,
                                  genesis_receipt=self.genesis_receipt)

    def snapshot(self, path):
        with closing(self.connect(path)) as db:
            return tuple(db.iterdump())

    def test_claim_cas_stale_witness_and_exact_operation_recovery(self):
        before = self.snapshot(self.journal_path)
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            witness, intent = authority.publish_claim(
                self.witness, self.intent, journal)
            self.assertEqual(intent, self.intent)
            self.assertEqual(witness, self.pending.local_comparison_witness())
            with self.assertRaisesRegex(ValueError, "AUTHORITY_WITNESS_MISMATCH"):
                authority.publish_claim(self.witness, self.intent, journal)
            with self.assertRaisesRegex(ValueError, "AUTHORITY_INTENT_PENDING"):
                authority.publish_claim(witness, self.intent, journal)
        self.assertEqual(self.snapshot(self.journal_path), before)
        authority_before = self.snapshot(self.authority_path)
        with closing(self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            self.assertEqual(authority.recover_published_claim(
                self.genesis, self.intent), (witness, self.intent))
            wrong = replace(self.intent, receipt=digest("other command"))
            with self.assertRaisesRegex(ValueError, "AUTHORITY_OPERATION_CONFLICT"):
                authority.recover_published_claim(self.genesis, wrong)
        self.assertEqual(self.snapshot(self.authority_path), authority_before)

    def test_interrupted_append_rolls_back_then_exact_replay_after_restart(self):
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            witness, _ = OfflineIntentAuthority(store).publish_claim(
                self.witness, self.intent, journal)
        before = self.snapshot(self.journal_path)
        authority_before = self.snapshot(self.authority_path)
        original = SessionWriterFence._append

        def interrupt(fence, *args, **kwargs):
            original(fence, *args, **kwargs)
            raise KeyboardInterrupt("synthetic interruption before commit")

        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            with patch.object(SessionWriterFence, "_append", interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    OfflineIntentAuthority(store).reconcile_local(witness, journal)
            self.assertFalse(journal.in_transaction)
            self.assertFalse(store.in_transaction)
        self.assertEqual(self.snapshot(self.journal_path), before)
        self.assertEqual(self.snapshot(self.authority_path), authority_before)
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            self.assertEqual(authority.reconcile_local(witness, journal),
                             self.intent.successor)
        # Discard first response and repeat from reopened stores.
        after = self.snapshot(self.journal_path)
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            self.assertEqual(authority.reconcile_local(witness, journal),
                             self.intent.successor)
            self.assertEqual(self.fence(journal).snapshot().pending, (self.work,))
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                self.fence(journal).verify_anchored_snapshot(self.genesis)
        self.assertEqual(self.snapshot(self.journal_path), after)
        self.assertEqual(self.snapshot(self.authority_path), authority_before)

    def test_canonical_cas_and_challenge_reject_wrong_state(self):
        wire = self.proposal.canonical_bytes()
        self.assertEqual(decode_cas_proposal(wire), self.proposal)
        for bad in (b" " + wire, wire.replace(b"authority-cas-proposal.v1",
                                               b"authority-cas-proposal.v2"),
                    b"x" * 4097):
            with self.subTest(bad=bad[:32]), self.assertRaises(ValueError):
                decode_cas_proposal(bad)
        for state in (replace(self.pending, account_digest=digest("other")),
                      replace(self.pending, generation=2),
                      replace(self.pending, pending=replace(
                          self.intent, successor=replace(
                              self.intent.successor,
                              history_digest=digest("invented history"))))):
            with self.subTest(state=state), self.assertRaises(ValueError):
                replace(self.proposal, successor=state).canonical_bytes()
        challenge = digest("fresh challenge")
        response = current_read_challenge_bytes(self.pending, challenge)
        compare_current_read(self.pending, challenge, response)
        for expected, nonce in ((self.initial, challenge),
                                (self.pending, digest("new challenge")),
                                (replace(self.pending, generation=2), challenge)):
            with self.subTest(expected=expected, nonce=nonce):
                with self.assertRaisesRegex(ValueError, "CURRENT_READ_MISMATCH"):
                    compare_current_read(expected, nonce, response)
        with self.assertRaises(ValueError):
            compare_current_read(self.pending, challenge, None)

    def test_draining_is_one_way_and_preserves_pending_intent(self):
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            witness, _ = authority.publish_claim(self.witness, self.intent, journal)
            draining = authority.propose_draining(witness)
            with self.assertRaisesRegex(ValueError, "DRAIN_PROPOSAL_MISMATCH"):
                authority.begin_draining(witness, digest("wrong"))
            self.assertEqual(authority.begin_draining(witness, draining), draining)
            self.assertEqual(authority.begin_draining(draining, draining), draining)
            with self.assertRaisesRegex(ValueError, "AUTHORITY_WITNESS_MISMATCH"):
                authority.begin_draining(witness, draining)
            with self.assertRaisesRegex(ValueError, "AUTHORITY_DRAINING"):
                authority.publish_claim(draining, self.intent, journal)
            self.assertEqual(authority.recover_published_claim(
                self.genesis, self.intent), (draining, self.intent))
            self.assertEqual(self.fence(journal).candidate_anchor(), self.genesis)

    def test_combined_checkpoint_requires_all_domains_and_same_identity(self):
        identity = CombinedCheckpointIdentity(digest("authority"), digest("account"),
                                              1, digest("enrollment"), digest("gate"))
        components = {domain: CheckpointComponent(domain, identity, digest(domain))
                      for domain in ("provider", "equity", "oms")}
        expected = hashlib.sha256(canonical([
            "alphora.combined-financial-checkpoint.v1", identity.fields(),
            [[domain, digest(domain)] for domain in ("provider", "equity", "oms")],
        ])).hexdigest()
        def combine(**overrides):
            return combined_checkpoint_digest(expected_identity=identity,
                                              **(components | overrides))
        self.assertEqual(combine(), expected)
        for domain, component in components.items():
            with self.subTest(domain=domain):
                self.assertNotEqual(combine(**{domain: replace(
                    component, digest=digest("changed " + domain))}), expected)
                for bad in (None, replace(component, domain="wrong"),
                            replace(component, identity=replace(identity, generation=2)),
                            replace(component, identity=replace(
                                identity, account_digest=digest("wrong account")))):
                    with self.assertRaises(ValueError):
                        combine(**{domain: bad})


    def test_competing_claims_same_witness_commit_exactly_one(self):
        with closing(self.connect(self.journal_path)) as journal:
            other_work, other_receipt = digest("other work"), digest("other receipt")
            other = PendingIntent(
                self.genesis, self.fence(journal).propose_anchored_append(
                    self.genesis, action="CLAIM", work_id=other_work,
                    receipt=other_receipt),
                "CLAIM", other_work, other_receipt)
        before = self.snapshot(self.journal_path)
        barrier = Barrier(2)

        def publish(intent):
            with closing(self.connect(self.journal_path)) as journal, closing(
                    self.connect(self.authority_path)) as store:
                barrier.wait(timeout=10)
                try:
                    result = OfflineIntentAuthority(store).publish_claim(
                        self.witness, intent, journal)
                except ValueError as exc:
                    result = str(exc)
                self.assertFalse(store.in_transaction)
                self.assertFalse(journal.in_transaction)
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(publish, intent) for intent in (self.intent, other)]
            results = [task.result(timeout=20) for task in tasks]
        self.assertEqual(results.count("AUTHORITY_WITNESS_MISMATCH"), 1)
        winner = next(result for result in results if isinstance(result, tuple))
        self.assertEqual(results.count(winner), 1)
        witness, intent = winner
        self.assertIn(intent, (self.intent, other))
        loser = other if intent == self.intent else self.intent
        self.assertEqual(self.snapshot(self.journal_path), before)
        authority_before = self.snapshot(self.authority_path)
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            self.assertEqual(authority.recover_published_claim(self.genesis, intent),
                             winner)
            with self.assertRaisesRegex(ValueError, "AUTHORITY_OPERATION_NOT_FOUND"):
                authority.recover_published_claim(self.genesis, loser)
            self.assertEqual(authority.reconcile_local(witness, journal),
                             intent.successor)
            self.assertEqual(authority.reconcile_local(witness, journal),
                             intent.successor)
            self.assertEqual(self.fence(journal).snapshot().pending,
                             (intent.work_id,))
        self.assertEqual(self.snapshot(self.authority_path), authority_before)

    def test_hard_process_death_before_and_after_journal_commit(self):
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            witness, _ = OfflineIntentAuthority(store).publish_claim(
                self.witness, self.intent, journal)
        before = self.snapshot(self.journal_path)
        authority_before = self.snapshot(self.authority_path)
        # Separate interpreter exits without Python exception unwinding.
        child = """
import os
import sqlite3
import sys
from alphora.session_authority import OfflineIntentAuthority
from alphora.session_writer_fence import SessionWriterFence

journal = sqlite3.connect(sys.argv[1], isolation_level=None)
store = sqlite3.connect(sys.argv[2], isolation_level=None)
for db in (journal, store):
    db.execute("PRAGMA synchronous=FULL")
mode = sys.argv[4]
method = "_append" if mode == "before" else "reconcile_anchored_append"
original = getattr(SessionWriterFence, method)
def die(fence, *args, **kwargs):
    original(fence, *args, **kwargs)
    os._exit(71 if mode == "before" else 72)
setattr(SessionWriterFence, method, die)
OfflineIntentAuthority(store).reconcile_local(sys.argv[3], journal)
raise AssertionError("crash cutpoint not reached")
"""
        for mode, status, expected in (
                ("before", 71, self.genesis),
                ("after", 72, self.intent.successor)):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, "-c", child, str(self.journal_path),
                     str(self.authority_path), witness, mode],
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(self.snapshot(self.authority_path), authority_before)
                with closing(self.connect(self.journal_path)) as journal, closing(
                        self.connect(self.authority_path)) as store:
                    self.assertEqual(self.fence(journal).candidate_anchor(), expected)
                    self.assertEqual(OfflineIntentAuthority(store).recover_published_claim(
                        self.genesis, self.intent), (witness, self.intent))
                if mode == "before":
                    self.assertEqual(self.snapshot(self.journal_path), before)
        committed = self.snapshot(self.journal_path)
        with closing(self.connect(self.journal_path)) as journal, closing(
                self.connect(self.authority_path)) as store:
            authority = OfflineIntentAuthority(store)
            self.assertEqual(authority.reconcile_local(witness, journal),
                             self.intent.successor)
            self.assertEqual(self.fence(journal).snapshot().pending, (self.work,))
            self.assertFalse(journal.in_transaction)
            self.assertFalse(store.in_transaction)
        self.assertEqual(self.snapshot(self.journal_path), committed)
        self.assertEqual(self.snapshot(self.authority_path), authority_before)


if __name__ == "__main__":
    unittest.main()
