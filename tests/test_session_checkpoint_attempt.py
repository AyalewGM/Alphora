"""Fixture correlation only, not independent authority or cryptography."""
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_checkpoint_attempt import (
    CorrelatedCheckpointGate, CorrelatedIntentGuardedStore, attempt_reply_bytes,
)
import test_session_checkpoint_intent as intent_fixture
from test_session_authority_checkpoint_admission import Store
from test_session_checkpoint_proof_gate import FixtureProofs


class Transport:
    def __init__(self, identity, oracle, initial):
        self.identity, self.oracle = identity, oracle
        self.digest, self.revision = initial, 0
        self.pending = None
        self.lost = False
        self.foreign = False
        self.replay = None

    def proof(self, attempt, challenge, claim, action, successor=None):
        return self.oracle.issue(self.identity, attempt_reply_bytes(
            self.identity, attempt, challenge, claim, action=action,
            successor=successor))

    def begin_attempt(self, identity, attempt, challenge):
        if self.pending is not None:
            raise ValueError("PENDING")
        claim = CheckpointTicket(attempt, self.revision, self.digest)
        self.pending = (attempt, claim)
        proof = self.proof(attempt, challenge, claim, "BEGIN")
        if self.lost:
            raise RuntimeError("BEGIN reply lost")
        return claim, proof

    def inspect_pending_attempt(self, identity, attempt, challenge):
        if self.replay is not None:
            return self.replay
        if self.pending is None or self.pending[0] != attempt:
            raise ValueError("UNKNOWN_ATTEMPT")
        claim = self.pending[1]
        return claim, self.proof("f"*64 if self.foreign else attempt,
                                 challenge, claim, "INSPECT_PENDING")

    def confirm_attempt(self, identity, attempt, challenge, claim, successor):
        if self.pending != (attempt, claim):
            raise ValueError("UNKNOWN_ATTEMPT")
        self.pending = None
        self.digest, self.revision = successor, claim.revision + 1
        return self.proof(attempt, challenge, claim, "CONFIRM", successor)


class CorrelationTests(unittest.TestCase):
    setUp = intent_fixture.CheckpointIntentTests.setUp
    journal = intent_fixture.CheckpointIntentTests.journal
    digest = intent_fixture.CheckpointIntentTests.digest

    def adapter(self):
        return CorrelatedCheckpointGate(self.transport, pinned_identity=self.identity,
                                        verify_proof=self.oracle.verify)

    def setup_transport(self):
        self.oracle = FixtureProofs()
        self.transport = Transport(self.identity, self.oracle, self.initial)

    def wrapper(self):
        return CorrelatedIntentGuardedStore(Store(self.provider), self.adapter(),
                                            self.journal(), pinned_identity=self.identity)

    def test_lost_begin_correlates_without_releasing_quarantine(self):
        self.setup_transport()
        self.transport.lost = True
        with self.assertRaisesRegex(RuntimeError, "BEGIN reply lost"):
            with self.wrapper().transaction():
                self.fail("entered provider")
        phase, attempt, *rest = self.journal().state()
        self.assertEqual(phase, "STARTED")
        self.assertEqual(rest, [None, None, None, None])
        self.assertEqual(self.adapter().inspect_pending_attempt(self.identity, attempt),
                         self.transport.pending[1])
        self.assertEqual(self.transport.pending[0], attempt)
        self.assertEqual(self.digest(), self.initial)
        self.assertEqual(self.journal().state()[0], "STARTED")
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("unresolved attempt admitted")

    def test_foreign_attempt_stale_proof_and_wrong_confirmation_rejected(self):
        self.setup_transport()
        gate = self.adapter()
        attempt = "7"*64
        claim = gate.begin_attempt(self.identity, attempt)
        cold = self.adapter()
        with self.assertRaisesRegex(ValueError, "UNKNOWN_ATTEMPT"):
            cold.inspect_pending_attempt(self.identity, "8"*64)
        self.transport.foreign = True
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            cold.inspect_pending_attempt(self.identity, attempt)
        self.transport.replay = (claim, self.transport.proof(
            attempt, "9"*64, claim, "INSPECT_PENDING"))
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            cold.inspect_pending_attempt(self.identity, attempt)
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            gate.confirm_attempt(self.identity, "8"*64, claim, self.initial)
        self.assertEqual(self.transport.pending, (attempt, claim))

    def test_two_successive_correlated_transactions(self):
        self.setup_transport()
        wrapper = self.wrapper()
        attempts = []
        for _ in range(2):
            with wrapper.transaction() as tx:
                phase, attempt, ticket, revision, prior, successor = self.journal().state()
                self.assertEqual(phase, "BOUND")
                self.assertEqual(self.transport.pending[0], attempt)
                attempts.append(attempt)
                tx.tick()
            self.assertEqual(self.journal().state()[0], "COMPLETE")
        self.assertNotEqual(*attempts)
        self.assertEqual(self.transport.revision, 2)
        self.assertEqual(self.transport.digest, self.digest())
