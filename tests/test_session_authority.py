"""Offline intent authority tests; no settlement or trading call sites."""
from dataclasses import replace
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alphora.session_authority import OfflineIntentAuthority, PendingIntent
from alphora.session_writer_fence import SessionWriterFence


class OfflineIntentAuthorityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.journal = self.connect("journal.db")
        self.authority = self.connect("authority.db")
        self.fence = SessionWriterFence(
            self.journal, session_id="2026-11-30", genesis_receipt="a"*64)
        self.fence.bootstrap()
        self.genesis = self.fence.candidate_anchor()
        self.store = OfflineIntentAuthority(self.authority)

    def connect(self, name):
        db = sqlite3.connect(self.root / name)
        self.addCleanup(db.close)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def reserve(self, witness, work="b"):
        return self.store.reserve_claim(
            witness, self.genesis, self.journal, work_id=work*64,
            command_receipt="c"*64)

    def test_durable_cas_exact_reconciliation_and_reopen(self):
        initial = self.store.enroll(self.genesis, self.journal)
        pending, intent = self.reserve(initial)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)
        other = OfflineIntentAuthority(self.connect("authority.db"))
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            other.reserve_claim(initial, self.genesis, self.journal,
                                work_id="d"*64, command_receipt="e"*64)
        with self.assertRaisesRegex(ValueError, "INTENT_PENDING"):
            self.reserve(pending, "d")
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            other.reconcile_local(initial, self.journal)
        self.assertEqual(other.reconcile_local(pending, self.journal), intent.successor)
        self.assertEqual(other.reconcile_local(pending, self.journal), intent.successor)
        self.assertEqual(self.fence.snapshot().pending, ("b"*64,))
        with self.assertRaisesRegex(ValueError, "INTENT_PENDING"):
            self.reserve(pending)
        with self.assertRaisesRegex(ValueError, "ANCHOR_MISMATCH"):
            self.store.enroll(self.genesis, self.journal)  # already enrolled or journal advanced

    def test_reject_missing_restored_witness_and_distinct_file(self):
        with self.assertRaisesRegex(ValueError, "DISTINCT_FILE"):
            OfflineIntentAuthority(self.journal).enroll(self.genesis, self.journal)
        initial = self.store.enroll(self.genesis, self.journal)
        old_payload = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()[0]
        pending, _ = self.reserve(initial)
        self.authority.execute("UPDATE session_authority SET payload=?", (old_payload,))
        self.authority.commit()
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            self.store.reconcile_local(pending, self.journal)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)

    def test_conflicting_local_history_is_not_repaired(self):
        initial = self.store.enroll(self.genesis, self.journal)
        pending, _ = self.reserve(initial)
        self.fence.claim("d"*64, "e"*64, expected_revision=1)
        actual = self.fence.candidate_anchor()
        with self.assertRaisesRegex(ValueError, "ANCHOR_MISMATCH"):
            self.store.reconcile_local(pending, self.journal)
        self.assertEqual(self.fence.candidate_anchor(), actual)

    def proposal(self):
        work, receipt = "b"*64, "c"*64
        successor = self.fence.propose_anchored_append(
            self.genesis, action="CLAIM", work_id=work, receipt=receipt)
        return PendingIntent(self.genesis, successor, "CLAIM", work, receipt)

    def test_pinned_publication_and_exact_operation_lookup(self):
        initial = self.store.enroll(self.genesis, self.journal)
        intent = self.proposal()
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_FOUND"):
            self.store.recover_published_claim(self.genesis, intent)
        bad = replace(intent, successor=replace(intent.successor, history_digest="f"*64))
        with self.assertRaisesRegex(ValueError, "PROPOSAL_MISMATCH"):
            self.store.publish_claim(initial, bad, self.journal)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)
        witness, _ = self.store.publish_claim(initial, intent, self.journal)
        other = OfflineIntentAuthority(self.connect("authority.db"))
        self.assertEqual(other.recover_published_claim(self.genesis, intent),
                         (witness, intent))
        with self.assertRaisesRegex(ValueError, "OPERATION_CONFLICT"):
            other.recover_published_claim(self.genesis, replace(intent, receipt="d"*64))
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_FOUND"):
            other.recover_published_claim(self.genesis, replace(intent, work_id="d"*64))
        with self.assertRaisesRegex(ValueError, "ENROLLMENT_MISMATCH"):
            other.recover_published_claim(
                replace(self.genesis, history_digest="f"*64), intent)
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            other.publish_claim(initial, intent, self.journal)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)
        self.assertEqual(other.reconcile_local(witness, self.journal), intent.successor)
        self.assertEqual(other.recover_published_claim(self.genesis, intent),
                         (witness, intent))

    def test_process_exit_after_publication_before_response_or_append(self):
        initial = self.store.enroll(self.genesis, self.journal)
        intent = self.proposal()
        # Separate process really exits after authority commit, without returning
        # a witness to the parent or closing SQLite via Python cleanup.
        script = """
import os, sqlite3, sys
from alphora.session_authority import OfflineIntentAuthority, PendingIntent
from alphora.session_writer_fence import SessionWriterFence
authority, journal = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
authority.execute("PRAGMA synchronous=FULL")
journal.execute("PRAGMA synchronous=FULL")
fence = SessionWriterFence(journal, session_id="2026-11-30", genesis_receipt="a"*64)
anchor = fence.candidate_anchor()
work, receipt = "b"*64, "c"*64
successor = fence.propose_anchored_append(anchor, action="CLAIM", work_id=work, receipt=receipt)
OfflineIntentAuthority(authority).publish_claim(
    sys.argv[3], PendingIntent(anchor, successor, "CLAIM", work, receipt), journal)
os._exit(73)
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.root / "authority.db"),
             str(self.root / "journal.db"), initial],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(child.returncode, 73, child.stderr)
        other = OfflineIntentAuthority(self.connect("authority.db"))
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)
        witness, recovered = other.recover_published_claim(self.genesis, intent)
        self.assertEqual(recovered, intent)
        self.assertEqual(other.reconcile_local(witness, self.journal), intent.successor)
        self.assertEqual(other.reconcile_local(witness, self.journal), intent.successor)
        self.assertEqual(self.fence.snapshot().pending, ("b"*64,))

    def test_draining_veto_persists_without_pending_claim(self):
        initial = self.store.enroll(self.genesis, self.journal)
        proposed = self.store.propose_draining(initial)
        self.assertNotEqual(proposed, initial)
        with self.assertRaisesRegex(ValueError, "DRAIN_PROPOSAL_MISMATCH"):
            self.store.begin_draining(initial, "f"*64)
        self.assertEqual(self.store.propose_draining(initial), proposed)
        self.assertEqual(self.store.begin_draining(initial, proposed), proposed)
        reopened = OfflineIntentAuthority(self.connect("authority.db"))
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            reopened.begin_draining(initial, proposed)
        self.assertEqual(reopened.begin_draining(proposed, proposed), proposed)
        with self.assertRaisesRegex(ValueError, "DRAINING"):
            reopened.publish_claim(proposed, self.proposal(), self.journal)
        with self.assertRaisesRegex(ValueError, "DRAINING"):
            self.reserve(proposed)
        with self.assertRaisesRegex(ValueError, "NO_PENDING_INTENT"):
            reopened.reconcile_local(proposed, self.journal)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)

    def test_draining_preserves_pending_and_exact_local_replay(self):
        initial = self.store.enroll(self.genesis, self.journal)
        pending, intent = self.reserve(initial)
        proposed = self.store.propose_draining(pending)
        self.store.begin_draining(pending, proposed)
        reopened = OfflineIntentAuthority(self.connect("authority.db"))
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            reopened.reconcile_local(pending, self.journal)
        self.assertEqual(reopened.recover_published_claim(self.genesis, intent),
                         (proposed, intent))
        self.assertEqual(reopened.reconcile_local(proposed, self.journal),
                         intent.successor)
        self.assertEqual(reopened.reconcile_local(proposed, self.journal),
                         intent.successor)
        self.assertEqual(self.fence.snapshot().pending, ("b"*64,))
        with self.assertRaisesRegex(ValueError, "DRAINING"):
            self.reserve(proposed, "d")
        self.assertEqual(reopened.begin_draining(proposed, proposed), proposed)
