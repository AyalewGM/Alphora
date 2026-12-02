"""Offline proof adapter + actual archived replay; no trusted service claim."""
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_checkpoint_proof_gate import ProofBoundCheckpointGate
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from test_session_checkpoint_proof_gate import FixtureProofs, Transport
from test_replay_segment_seals import store, cmd, BUY, FILL, EXIT


class ProofBoundArchivedReplayTests(unittest.TestCase):
    def test_pinned_verifier_rejects_substitute_and_accepts_archived_exit(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "provider.db"
            backup = Path(root) / "old.db"
            identity = CombinedCheckpointIdentity(
                "a"*64, "b"*64, 1, "c"*64, "d"*64)
            config = dict(max_events=4, reserve_exit_capacity=True,
                          guarded_authority=identity.authority_id,
                          archive_sealed_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            initial = replay.checkpoint_digest_fixture()
            with sqlite3.connect(path) as source, sqlite3.connect(backup) as dest:
                source.backup(dest)
            oracle = FixtureProofs()
            trusted = Transport(oracle, identity)
            trusted.claim = CheckpointTicket("1"*64, 0, initial)
            def gate(transport):
                return ProofBoundCheckpointGate(
                    transport, pinned_identity=identity,
                    verify_proof=oracle.verify)
            with replay.guarded_transaction_fixture(gate(trusted)) as tx:
                ack = tx.execute_fixture("buy", BUY)
                fill = tx.execute_fixture("fill", FILL)
                tx.execute_fixture("mark", EXIT)
                held = tx.checkpoint_digest()
            self.assertEqual(trusted.claim.expected_digest, held)
            old = store(backup, **config)
            substitute = Transport(FixtureProofs(), identity)
            substitute.claim = CheckpointTicket("1"*64, 0, initial)
            with self.assertRaisesRegex(ValueError, "CHECKPOINT_PROOF_UNAUTHENTICATED"):
                with old.guarded_transaction_fixture(gate(substitute)):
                    self.fail("untrusted transport admitted")
            self.assertEqual(old.checkpoint_digest_fixture(), initial)
            cold = store(path, **config)
            self.assertEqual(cold.checkpoint_digest_fixture(), held)
            sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
            close = cmd("advance", {"SPY": "33.33"},
                        "2026-11-30T15:02:00+00:00")
            with cold.guarded_transaction_fixture(gate(trusted)) as tx:
                self.assertTrue(tx.execute_fixture("sell", sell)["accepted"])
                self.assertEqual(len(tx.execute_fixture("exit", close)), 1)
                self.assertEqual(tx.execute_fixture("buy", BUY), ack)
                self.assertEqual(tx.execute_fixture("fill", FILL), fill)
                successor = tx.checkpoint_digest()
            self.assertEqual(trusted.claim.revision, 2)
            self.assertEqual(trusted.claim.expected_digest, successor)
            reopened = store(path, **config)
            self.assertEqual(reopened.checkpoint_digest_fixture(), successor)
            self.assertEqual(reopened.capacity_checkpoint_fixture()[0], 5)
            self.assertEqual(reopened.inspect_fixture().positions(), ())
            self.assertEqual(reopened.inspect_fixture().account_snapshot().cash,
                             D("99999.96"))
            self.assertEqual(reopened.inspect_fixture().account_snapshot().reserved_cash,
                             D("0"))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM archive_events").fetchone(), (4,))
            # A legitimate authority also rejects the old provider checkpoint.
            with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
                with old.guarded_transaction_fixture(gate(trusted)):
                    self.fail("old provider admitted")
            self.assertEqual(old.checkpoint_digest_fixture(), initial)
            self.assertTrue(trusted.pending)
