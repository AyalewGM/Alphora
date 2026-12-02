"""Synthetic recovery reply tests; no actual signing or service."""
from dataclasses import replace
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_checkpoint_recovery import (
    RecoveryFinding, RecoveryObservation, inspect_checkpoint_recovery,
    recovery_reply_bytes,
)


class ReadOnlyTransport:
    def __init__(self, identity, observation):
        self.identity = identity
        self.observation = observation
        self.proofs = set()
        self.reply = None
        self.replay = False
        self.calls = 0

    def inspect_recovery(self, identity, challenge, claim):
        self.calls += 1
        if self.replay:
            return self.reply
        message = recovery_reply_bytes(self.identity, challenge, self.observation)
        proof = b"synthetic-recovery-proof"
        self.proofs.add((self.identity.gate_identity_digest, message, proof))
        self.reply = (self.observation, proof)
        return self.reply

    def verify(self, gate_id, message, proof):
        return (gate_id, message, proof) in self.proofs


class CheckpointRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.identity = CombinedCheckpointIdentity(
            "a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.claim = CheckpointTicket("1"*64, 7, "2"*64)
        self.pending = RecoveryObservation(self.claim, "PENDING", 7, "2"*64)
        self.confirmed = RecoveryObservation(self.claim, "CONFIRMED", 8, "3"*64)
        self.transport = ReadOnlyTransport(self.identity, self.pending)

    def inspect(self, actual, successor="3"*64, **overrides):
        args = dict(pinned_identity=self.identity,
                    verify_proof=self.transport.verify,
                    original_claim=self.claim, intended_successor=successor,
                    provider_digest=actual)
        args.update(overrides)
        return inspect_checkpoint_recovery(self.transport, **args)

    def test_pending_predecessor_successor_and_noop_remain_pending(self):
        self.assertIs(self.inspect("2"*64), RecoveryFinding.PENDING_PREDECESSOR)
        self.assertIs(self.inspect("3"*64), RecoveryFinding.PENDING_SUCCESSOR)
        self.assertIs(self.inspect("2"*64, "2"*64),
                      RecoveryFinding.PENDING_INDETERMINATE)
        self.assertEqual(self.transport.observation, self.pending)
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            self.inspect("4"*64)

    def test_confirmed_exact_successor_and_restored_provider(self):
        self.transport.observation = self.confirmed
        self.assertIs(self.inspect("3"*64), RecoveryFinding.CONFIRMED_MATCH)
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            self.inspect("2"*64)
        with self.assertRaisesRegex(ValueError, "MISMATCH"):
            self.inspect("3"*64, "4"*64)
        self.assertEqual(self.transport.observation, self.confirmed)

    def test_fresh_challenge_and_pinned_identity_reject_replacement(self):
        self.inspect("2"*64)
        self.transport.replay = True
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            self.inspect("2"*64)
        self.transport.replay = False
        self.transport.identity = replace(self.identity, gate_identity_digest="e"*64)
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            self.inspect("2"*64)

    def test_foreign_receipt_and_inconsistent_retained_state(self):
        self.transport.observation = replace(
            self.confirmed, claim=replace(self.claim, ticket="9"*64))
        with self.assertRaisesRegex(ValueError, "FOREIGN_CLAIM"):
            self.inspect("3"*64)
        for bad in (replace(self.pending, retained_digest="3"*64),
                    replace(self.confirmed, retained_revision=9),
                    replace(self.pending, state="CLEAR")):
            self.transport.observation = bad
            with self.assertRaises(ValueError):
                self.inspect("2"*64)

    def test_unknown_claim_and_untrusted_verifier_do_not_resolve(self):
        with self.assertRaisesRegex(ValueError, "CLAIM"):
            self.inspect("2"*64, original_claim=None)
        self.assertEqual(self.transport.calls, 0)
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            self.inspect("2"*64, verify_proof=lambda *args: 1)
        self.assertEqual(self.transport.observation, self.pending)
