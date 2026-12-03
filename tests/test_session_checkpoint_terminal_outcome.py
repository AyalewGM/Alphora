"""Synthetic terminal-outcome proofs; no independent service or release."""
from dataclasses import replace
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_checkpoint_terminal_outcome import (
    TerminalOutcome, TerminalOutcomeInspector, terminal_outcome_bytes,
)


class Witness:
    def __init__(self):
        self.accepted = set()
        self.outcome = TerminalOutcome("ABORTED", "2"*64)
        self.reply = None
        self.replay = False
        self.missing = False
        self.sign_as = None

    def inspect_terminal_outcome(self, identity, witness, attempt, challenge,
                                 claim, phase, successor):
        if self.missing:
            raise ValueError("MISSING_TERMINAL_EVIDENCE")
        if self.replay:
            return self.reply
        message = terminal_outcome_bytes(identity, witness, attempt, challenge,
                                         claim, phase, successor, self.outcome)
        proof = b"synthetic"
        self.accepted.add((self.sign_as or witness, message, proof))
        self.reply = self.outcome, proof
        return self.reply

    def verify(self, witness, message, proof):
        return (witness, message, proof) in self.accepted


class TerminalOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.identity = CombinedCheckpointIdentity(
            "a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.provider = "e"*64
        self.claim = CheckpointTicket("1"*64, 0, "2"*64)
        self.witness = Witness()
        self.inspector = TerminalOutcomeInspector(
            self.witness, pinned_identity=self.identity,
            pinned_provider_witness=self.provider,
            verify_proof=self.witness.verify)

    def inspect(self, **overrides):
        kwargs = dict(attempt="3"*64, claim=self.claim, phase="PREPARED",
                      intended_successor="4"*64, observed_digest="2"*64)
        kwargs.update(overrides)
        return self.inspector.inspect(**kwargs)

    def test_positive_sealed_abort_in_bound_and_prepared(self):
        for phase, successor in (("BOUND", None), ("PREPARED", "4"*64)):
            with self.subTest(phase=phase):
                self.assertEqual(self.inspect(phase=phase,
                    intended_successor=successor), self.witness.outcome)

    def test_missing_receipt_not_abort_even_at_predecessor(self):
        self.witness.missing = True
        with self.assertRaisesRegex(ValueError, "MISSING_TERMINAL_EVIDENCE"):
            self.inspect()

    def test_committed_requires_prepared_and_exact_successor(self):
        self.witness.outcome = TerminalOutcome("COMMITTED", "4"*64)
        self.assertEqual(self.inspect(observed_digest="4"*64), self.witness.outcome)
        with self.assertRaisesRegex(ValueError, "OUTCOME_DIGEST"):
            self.inspect(phase="BOUND", intended_successor=None)
        with self.assertRaisesRegex(ValueError, "OUTCOME_OBSERVATION_MISMATCH"):
            self.inspect()

    def test_fresh_challenge_and_separate_witness(self):
        self.inspect()
        self.witness.replay = True
        with self.assertRaisesRegex(ValueError, "OUTCOME_UNAUTHENTICATED"):
            self.inspect()
        self.witness.replay = False
        self.witness.sign_as = self.identity.gate_identity_digest
        with self.assertRaisesRegex(ValueError, "OUTCOME_UNAUTHENTICATED"):
            self.inspect()
        with self.assertRaisesRegex(ValueError, "OUTCOME_WITNESS_NOT_DISTINCT"):
            TerminalOutcomeInspector(self.witness, pinned_identity=self.identity,
                pinned_provider_witness=self.identity.gate_identity_digest,
                verify_proof=self.witness.verify)

    def test_signature_message_binds_all_retained_intent_fields(self):
        args = [self.identity, self.provider, "3"*64, "5"*64,
                self.claim, "PREPARED", "4"*64, self.witness.outcome]
        original = terminal_outcome_bytes(*args)
        for index, value in (
            (0, replace(self.identity, generation=2)), (1, "f"*64),
            (2, "6"*64), (3, "7"*64),
            (4, replace(self.claim, ticket="8"*64)),
            (4, replace(self.claim, revision=1)), (6, "9"*64)):
            candidate = args.copy()
            candidate[index] = value
            self.assertNotEqual(terminal_outcome_bytes(*candidate), original)

    def test_untrusted_proof_and_unknown_outcome(self):
        self.inspector = TerminalOutcomeInspector(
            self.witness, pinned_identity=self.identity,
            pinned_provider_witness=self.provider, verify_proof=lambda *_: 1)
        with self.assertRaisesRegex(ValueError, "OUTCOME_UNAUTHENTICATED"):
            self.inspect()
        self.witness.outcome = TerminalOutcome("PENDING", "2"*64)
        with self.assertRaisesRegex(ValueError, "OUTCOME_NOT_TERMINAL"):
            self.inspect()


if __name__ == "__main__":
    unittest.main()
