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

    def test_draining_process_exit_at_commit_preserves_exact_pending(self):
        # Exercise the real authority method, intercepting only the SQLite
        # COMMIT call on the child connection. No Python cleanup on either cut.
        script = """
import os, sqlite3, sys
from alphora.session_authority import OfflineIntentAuthority

class CutConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if sql == "COMMIT" and sys.argv[4] == "before":
            os._exit(81)
        result = super().execute(sql, *args, **kwargs)
        if sql == "COMMIT" and sys.argv[4] == "after":
            os._exit(82)
        return result

db = sqlite3.connect(sys.argv[1], factory=CutConnection)
db.execute("PRAGMA synchronous=FULL")
OfflineIntentAuthority(db).begin_draining(sys.argv[2], sys.argv[3])
raise AssertionError("commit cut not reached")
"""
        for mode in ("delete", "wal"):
            for cut, exit_code in (("before", 81), ("after", 82)):
                with self.subTest(mode=mode, cut=cut):
                    prefix = f"{mode}-{cut}"
                    journal = self.connect(prefix + "-journal.db")
                    authority = self.connect(prefix + "-authority.db")
                    for db in (journal, authority):
                        self.assertEqual(db.execute(
                            f"PRAGMA journal_mode={mode}").fetchone()[0], mode)
                    fence = SessionWriterFence(
                        journal, session_id="2026-11-30", genesis_receipt="a"*64)
                    fence.bootstrap()
                    genesis = fence.candidate_anchor()
                    store = OfflineIntentAuthority(authority)
                    initial = store.enroll(genesis, journal)
                    pending, intent = store.reserve_claim(
                        initial, genesis, journal, work_id="b"*64,
                        command_receipt="c"*64)
                    proposed = store.propose_draining(pending)
                    authority.close()
                    child = subprocess.run(
                        [sys.executable, "-c", script,
                         str(self.root / (prefix + "-authority.db")),
                         pending, proposed, cut],
                        capture_output=True, text=True, timeout=20)
                    self.assertEqual(child.returncode, exit_code, child.stderr)
                    reopened = OfflineIntentAuthority(
                        self.connect(prefix + "-authority.db"))
                    current, stale = ((pending, proposed) if cut == "before"
                                      else (proposed, pending))
                    self.assertEqual(
                        reopened.recover_published_claim(genesis, intent),
                        (current, intent))
                    with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
                        reopened.propose_draining(stale)
                    self.assertEqual(reopened.propose_draining(current), proposed)
                    self.assertEqual(fence.candidate_anchor(), genesis)
                    self.assertEqual(
                        reopened.begin_draining(current, proposed), proposed)
                    with self.assertRaisesRegex(ValueError, "DRAINING"):
                        reopened.reserve_claim(
                            proposed, genesis, journal, work_id="d"*64,
                            command_receipt="e"*64)
                    for _ in range(2):
                        self.assertEqual(reopened.reconcile_local(proposed, journal),
                                         intent.successor)
                    self.assertEqual(fence.snapshot().pending, ("b"*64,))

    def test_competing_claim_and_drain_have_one_cas_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        # Two real store connections contend using the same retained witness.
        # Either ordering is valid; a second successful CAS is not.
        for mode in ("delete", "wal"):
            for trial in range(5):
                with self.subTest(mode=mode, trial=trial):
                    prefix = f"race-{mode}-{trial}"
                    jpath = self.root / (prefix + "-journal.db")
                    apath = self.root / (prefix + "-authority.db")
                    journal = self.connect(jpath.name)
                    authority = self.connect(apath.name)
                    for db in (journal, authority):
                        self.assertEqual(db.execute(
                            f"PRAGMA journal_mode={mode}").fetchone()[0], mode)
                    fence = SessionWriterFence(
                        journal, session_id="2026-11-30", genesis_receipt="a"*64)
                    fence.bootstrap()
                    genesis = fence.candidate_anchor()
                    store = OfflineIntentAuthority(authority)
                    initial = store.enroll(genesis, journal)
                    proposed = store.propose_draining(initial)
                    barrier = Barrier(2)

                    def contend(action):
                        from contextlib import closing
                        with closing(sqlite3.connect(apath, timeout=10)) as adb, \
                             closing(sqlite3.connect(jpath, timeout=10)) as jdb:
                            adb.execute("PRAGMA synchronous=FULL")
                            jdb.execute("PRAGMA synchronous=FULL")
                            other = OfflineIntentAuthority(adb)
                            barrier.wait(timeout=10)
                            try:
                                if action == "claim":
                                    witness, intent = other.reserve_claim(
                                        initial, genesis, jdb, work_id="b"*64,
                                        command_receipt="c"*64)
                                    return action, witness, intent
                                return action, other.begin_draining(
                                    initial, proposed), None
                            except ValueError as exc:
                                if str(exc) != "AUTHORITY_WITNESS_MISMATCH":
                                    raise
                                return action, None, None

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        futures = [pool.submit(contend, action)
                                   for action in ("claim", "drain")]
                        results = [future.result(timeout=20) for future in futures]
                    winners = [result for result in results if result[1] is not None]
                    self.assertEqual(len(winners), 1, results)
                    action, current, intent = winners[0]
                    self.assertEqual(fence.candidate_anchor(), genesis)
                    with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
                        store.propose_draining(initial)
                    final = store.propose_draining(current)
                    self.assertEqual(store.begin_draining(current, final), final)
                    with self.assertRaisesRegex(ValueError, "DRAINING"):
                        store.reserve_claim(
                            final, genesis, journal, work_id="d"*64,
                            command_receipt="e"*64)
                    if action == "claim":
                        self.assertEqual(store.recover_published_claim(genesis, intent),
                                         (final, intent))
                        self.assertEqual(store.reconcile_local(final, journal),
                                         intent.successor)
                        self.assertEqual(fence.snapshot().pending, ("b"*64,))
                    else:
                        self.assertEqual(current, proposed)
                        with self.assertRaisesRegex(ValueError, "NO_PENDING_INTENT"):
                            store.reconcile_local(final, journal)
                        self.assertEqual(fence.candidate_anchor(), genesis)

    def test_restored_pre_drain_record_rejects_retained_current_witness(self):
        initial = self.store.enroll(self.genesis, self.journal)
        pending, intent = self.reserve(initial)
        backup = self.authority.execute(
            "SELECT payload FROM session_authority").fetchone()[0]
        proposed = self.store.propose_draining(pending)
        self.store.begin_draining(pending, proposed)
        self.authority.execute("UPDATE session_authority SET payload=?", (backup,))
        self.authority.commit()
        reopened = OfflineIntentAuthority(self.connect("authority.db"))
        # A current independently retained witness detects the rollback.
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            reopened.reconcile_local(proposed, self.journal)
        with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
            reopened.begin_draining(proposed, proposed)
        # The offline lookup alone is not trusted latest-state evidence:
        # explicitly demonstrate the mismatch rather than using it to resume.
        recovered, recovered_intent = reopened.recover_published_claim(
            self.genesis, intent)
        self.assertEqual(recovered_intent, intent)
        self.assertNotEqual(recovered, proposed)
        self.assertEqual(self.fence.candidate_anchor(), self.genesis)


    def test_coordinated_restore_requires_independently_retained_witness(self):
        # Restore actual consistent SQLite backup pairs, not merely a changed
        # payload. The retained current witness stays outside both files.
        # This is a limitation demonstration, not an authenticated authority.
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode):
                journal = self.connect(mode + "-live-journal.db")
                authority = self.connect(mode + "-live-authority.db")
                restored_journal = self.connect(mode + "-old-journal.db")
                restored_authority = self.connect(mode + "-old-authority.db")
                for db in (journal, authority, restored_journal,
                           restored_authority):
                    self.assertEqual(db.execute(
                        f"PRAGMA journal_mode={mode}").fetchone()[0], mode)
                fence = SessionWriterFence(
                    journal, session_id="2026-11-30", genesis_receipt="a"*64)
                fence.bootstrap()
                genesis = fence.candidate_anchor()
                store = OfflineIntentAuthority(authority)
                initial = store.enroll(genesis, journal)
                # Quiescent, internally consistent pre-admission backups.
                journal.backup(restored_journal)
                authority.backup(restored_authority)
                pending, intent = store.reserve_claim(
                    initial, genesis, journal, work_id="b"*64,
                    command_receipt="c"*64)
                store.reconcile_local(pending, journal)
                retained = store.propose_draining(pending)
                store.begin_draining(pending, retained)
                live_payload = authority.execute(
                    "SELECT payload FROM session_authority").fetchone()
                old_payload = restored_authority.execute(
                    "SELECT payload FROM session_authority").fetchone()
                self.assertNotEqual(live_payload, old_payload)

                # Reopen both restored files; each is internally valid.
                restored_journal = self.connect(mode + "-old-journal.db")
                restored_authority = self.connect(mode + "-old-authority.db")
                old_fence = SessionWriterFence(
                    restored_journal, session_id="2026-11-30",
                    genesis_receipt="a"*64)
                old_store = OfflineIntentAuthority(restored_authority)
                self.assertEqual(old_fence.candidate_anchor(), genesis)
                for witness in (None, retained):
                    with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
                        old_store.reserve_claim(
                            witness, genesis, restored_journal,
                            work_id="d"*64, command_receipt="e"*64)
                    with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
                        old_store.reconcile_local(witness, restored_journal)
                    with self.assertRaisesRegex(ValueError, "WITNESS_MISMATCH"):
                        old_store.begin_draining(witness, retained)
                with self.assertRaisesRegex(ValueError, "OPERATION_NOT_FOUND"):
                    old_store.recover_published_claim(genesis, intent)
                self.assertEqual(restored_authority.execute(
                    "SELECT payload FROM session_authority").fetchone(),
                    old_payload)
                self.assertEqual(old_fence.candidate_anchor(), genesis)

                # Negative control on the discarded offline copy only:
                # an obsolete witness and consistent old pair are sufficient
                # for local CAS. Therefore local lookup/validation cannot
                # supply a trusted current witness or authorize any effect.
                stale_witness, competing = old_store.reserve_claim(
                    initial, genesis, restored_journal, work_id="d"*64,
                    command_receipt="e"*64)
                self.assertNotEqual(stale_witness, retained)
                self.assertNotEqual(competing, intent)
                self.assertEqual(old_fence.candidate_anchor(), genesis)
                self.assertEqual(authority.execute(
                    "SELECT payload FROM session_authority").fetchone(),
                    live_payload)
                self.assertEqual(fence.candidate_anchor(), intent.successor)
                self.assertEqual(fence.snapshot().pending, ("b"*64,))
                with self.assertRaisesRegex(ValueError, "DRAINING"):
                    store.reserve_claim(
                        retained, genesis, journal, work_id="d"*64,
                        command_receipt="e"*64)
