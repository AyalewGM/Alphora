"""Offline intent authority tests; no settlement or trading call sites."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from alphora.session_authority import OfflineIntentAuthority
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
