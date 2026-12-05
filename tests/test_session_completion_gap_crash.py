"""Process-death containment at the offline completion journal/authority gap.

A deliberately unauthenticated fixture completion is used to exercise a
local crash cut. This is NOT settlement evidence, completion authorization,
or operational recovery: the authority must retain the unresolved intent.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.session_authority import OfflineIntentAuthority
from alphora.session_completion_record import (
    CompletionRecordCandidate, check_offline_completion_candidate)
from alphora.session_writer_fence import SessionWriterFence


_CHILD = """
import os, sqlite3, sys
from alphora.session_completion_record import CompletionRecordCandidate
from alphora.session_writer_fence import SessionWriterFence

path, mode, cut, encoded = sys.argv[1:]
record = CompletionRecordCandidate.from_canonical_bytes(bytes.fromhex(encoded))

class CutConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sql == "COMMIT" and cut == "before":
            if not self.in_transaction:
                raise AssertionError("missing transaction")
            os._exit(83)
        result = super().execute(sql, parameters)
        if sql == "COMMIT" and cut == "after":
            if self.in_transaction:
                raise AssertionError("uncommitted transaction")
            os._exit(84)
        return result

db = sqlite3.connect(path, factory=CutConnection)
if db.execute("PRAGMA journal_mode").fetchone() != (mode,):
    raise AssertionError("wrong journal mode")
db.execute("PRAGMA synchronous=FULL")
anchor = record.claim.successor
# Fixture only: no authority completion publication or financial action.
SessionWriterFence(db, session_id=anchor.session_id,
                   genesis_receipt=anchor.genesis_receipt).reconcile_anchored_append(
    anchor, record.completed_anchor, action="COMPLETE",
    work_id=record.claim.work_id, receipt=record.settlement_evidence_digest)
raise AssertionError("commit cut not reached")
"""


class CompletionGapCrashTests(unittest.TestCase):
    def connect(self, path):
        db = sqlite3.connect(path)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def test_completion_cut_never_clears_authority_or_reopens_admission(self):
        root = Path(__file__).resolve().parents[1]
        for mode in ("delete", "wal"):
            for cut, exit_code in (("before", 83), ("after", 84)):
                with self.subTest(mode=mode, cut=cut), tempfile.TemporaryDirectory() as tmp:
                    jpath = Path(tmp) / "journal.db"
                    apath = Path(tmp) / "authority.db"
                    with closing(self.connect(jpath)) as jdb, closing(self.connect(apath)) as adb:
                        for db in (jdb, adb):
                            self.assertEqual(db.execute(
                                "PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                        fence = SessionWriterFence(jdb, session_id="2026-11-30",
                                                   genesis_receipt="a"*64)
                        fence.bootstrap()
                        genesis = fence.candidate_anchor()
                        store = OfflineIntentAuthority(adb)
                        initial = store.enroll(genesis, jdb)
                        witness, claim = store.reserve_claim(
                            initial, genesis, jdb, work_id="b"*64,
                            command_receipt="c"*64)
                        store.reconcile_local(witness, jdb)
                        draining = store.propose_draining(witness)
                        store.begin_draining(witness, draining)
                        successor = fence.propose_anchored_append(
                            claim.successor, action="COMPLETE",
                            work_id=claim.work_id, receipt="d"*64)
                        record = CompletionRecordCandidate(
                            "e"*64, 1, 3, draining, claim, successor, "d"*64)
                        payload = adb.execute(
                            "SELECT payload FROM session_authority").fetchone()
                    child = subprocess.run(
                        [sys.executable, "-c", _CHILD, str(jpath), mode, cut,
                         record.canonical_bytes().hex()],
                        cwd=root, capture_output=True, text=True, timeout=20)
                    self.assertEqual(child.returncode, exit_code, child.stderr)
                    # Two fresh opens: neither a successful local append nor
                    # a lost response can establish financial finality.
                    for _ in range(2):
                        with closing(self.connect(jpath)) as jdb, closing(self.connect(apath)) as adb:
                            store = OfflineIntentAuthority(adb)
                            fence = SessionWriterFence(jdb, session_id=genesis.session_id,
                                                       genesis_receipt=genesis.genesis_receipt)
                            self.assertEqual(store.recover_published_claim(genesis, claim),
                                             (draining, claim))
                            self.assertEqual(store.propose_draining(draining), draining)
                            with self.assertRaisesRegex(ValueError, "AUTHORITY_DRAINING"):
                                store.reserve_claim(draining, genesis, jdb,
                                                    work_id="f"*64, command_receipt="c"*64)
                            def check():
                                return check_offline_completion_candidate(
                                    record, store, jdb, expected_account_digest="e"*64,
                                    expected_generation=1, expected_authority_sequence=3,
                                    expected_witness=draining)
                            if cut == "before":
                                self.assertIsNone(check())  # inert preflight only
                                self.assertEqual(store.reconcile_local(draining, jdb),
                                                 claim.successor)
                                self.assertEqual(fence.snapshot().pending, (claim.work_id,))
                                expected = claim.successor
                            else:
                                with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                                    check()
                                with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                                    store.reconcile_local(draining, jdb)
                                self.assertEqual(fence.snapshot().pending, ())
                                expected = successor
                            self.assertEqual(fence.candidate_anchor(), expected)
                            self.assertEqual(adb.execute(
                                "SELECT payload FROM session_authority").fetchone(), payload)
                            self.assertFalse(adb.in_transaction)
                            self.assertFalse(jdb.in_transaction)
