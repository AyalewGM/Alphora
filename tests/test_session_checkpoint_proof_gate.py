"""Synthetic proof-bound adapter tests, not cryptographic/service evidence."""
from contextlib import contextmanager
from dataclasses import replace
import unittest

from alphora.session_authority_checkpoint_admission import (
    CheckpointGuardedProviderStore, CheckpointTicket,
)
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_checkpoint_proof_gate import (
    ProofBoundCheckpointGate, checkpoint_reply_bytes,
)


class FixtureProofs:
    # Explicit test oracle, not a signature algorithm or credential.
    def __init__(self):
        self.accepted = set()

    def issue(self, identity, message):
        proof = b"fixture-proof"
        self.accepted.add((identity.gate_identity_digest, message, proof))
        return proof

    def verify(self, gate_id, message, proof):
        return (gate_id, message, proof) in self.accepted


class Transport:
    def __init__(self, oracle, identity):
        self.oracle = oracle
        self.identity = identity
        self.claim = CheckpointTicket("1"*64, 0, "2"*64)
        self.pending = False
        self.begin_reply = None
        self.confirm_reply = None
        self.replay_begin = False
        self.bad_confirm = False
        self.confirm_calls = 0

    def begin(self, identity, challenge):
        if self.replay_begin:
            return self.begin_reply
        if self.pending:
            raise ValueError("PENDING")
        self.pending = True
        self.begin_reply = (self.claim, self.oracle.issue(
            self.identity, checkpoint_reply_bytes(
                self.identity, challenge, self.claim)))
        return self.begin_reply

    def confirm(self, identity, challenge, claim, successor):
        self.confirm_calls += 1
        if not self.pending or claim != self.claim:
            raise ValueError("PENDING")
        self.pending = False
        self.claim = CheckpointTicket("3"*64, claim.revision+1, successor)
        actual = "4"*64 if self.bad_confirm else successor
        self.confirm_reply = self.oracle.issue(self.identity,
            checkpoint_reply_bytes(self.identity, challenge, claim,
                                   successor=actual))
        return self.confirm_reply


class Store:
    def __init__(self):
        self.entries = 0
        self.digest = "2"*64

    @contextmanager
    def transaction(self):
        self.entries += 1
        yield self

    def checkpoint_digest(self):
        return self.digest


class ProofBoundCheckpointGateTests(unittest.TestCase):
    def setUp(self):
        self.identity = CombinedCheckpointIdentity(
            "a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.oracle = FixtureProofs()
        self.transport = Transport(self.oracle, self.identity)

    def gate(self, transport=None):
        return ProofBoundCheckpointGate(
            self.transport if transport is None else transport,
            pinned_identity=self.identity, verify_proof=self.oracle.verify)

    def guarded(self, gate, store):
        return CheckpointGuardedProviderStore(
            store, gate, authority_id=self.identity.authority_id)

    def test_authenticated_begin_and_confirm_two_successive_transactions(self):
        gate = self.gate()
        store = Store()
        for value in ("5", "6"):
            with self.guarded(gate, store).transaction() as tx:
                tx.digest = value*64
        self.assertEqual(store.entries, 2)
        self.assertEqual(self.transport.claim.revision, 2)
        self.assertEqual(self.transport.claim.expected_digest, "6"*64)

    def test_fresh_authenticated_contradiction_after_confirmation_is_blocked(self):
        for revision, digest in ((0, "2"*64), (1, "2"*64), (2, "5"*64)):
            with self.subTest(revision=revision, digest=digest):
                transport = Transport(self.oracle, self.identity)
                gate, store = self.gate(transport), Store()
                with self.guarded(gate, store).transaction() as tx:
                    tx.digest = "5"*64
                self.assertEqual(store.entries, 1)
                # A restored or conflicting authority can produce a valid
                # proof for the *new* challenge. A matching restored local
                # provider would pass the digest comparison without continuity.
                transport.claim = CheckpointTicket("7"*64, revision, digest)
                store.digest = digest
                with self.assertRaisesRegex(ValueError, "^CHECKPOINT_PROOF_CONTINUITY_MISMATCH$"):
                    with self.guarded(gate, store).transaction():
                        self.fail("provider body entered")
                self.assertEqual(store.entries, 1)
                self.assertTrue(transport.pending)
                self.assertEqual(transport.confirm_calls, 1)
                with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
                    gate.begin_checkpoint(self.identity.authority_id)

    def test_replacement_gate_rejected_before_provider_entry(self):
        foreign = replace(self.identity, gate_identity_digest="e"*64)
        for substitute in (Transport(self.oracle, foreign),
                           Transport(FixtureProofs(), self.identity)):
            with self.subTest(gate=substitute.identity):
                gate, store = self.gate(substitute), Store()
                with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
                    with self.guarded(gate, store).transaction():
                        self.fail("provider body entered")
                self.assertEqual(store.entries, 0)
                with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
                    gate.begin_checkpoint(self.identity.authority_id)

    def test_old_authentic_begin_reply_cannot_be_replayed(self):
        gate = self.gate()
        claim = gate.begin_checkpoint(self.identity.authority_id)
        gate.confirm_checkpoint(self.identity.authority_id, claim, "5"*64)
        self.transport.replay_begin = True
        # Fresh instance models a cold client; old authentic reply has old nonce.
        store = Store()
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            with self.guarded(self.gate(), store).transaction():
                self.fail("provider body entered")
        self.assertEqual(store.entries, 0)

    def test_wrong_successor_confirmation_poisoned_without_retry(self):
        self.transport.bad_confirm = True
        gate, store = self.gate(), Store()
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            with self.guarded(gate, store).transaction() as tx:
                tx.digest = "5"*64
        self.assertEqual(store.digest, "5"*64)
        self.assertEqual(self.transport.confirm_calls, 1)
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            gate.begin_checkpoint(self.identity.authority_id)
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            gate.confirm_checkpoint(self.identity.authority_id,
                                    self.transport.claim, "5"*64)
        self.assertEqual(self.transport.confirm_calls, 1)

    def test_proof_binds_identity_ticket_revision_and_action(self):
        claim = self.transport.claim
        challenge = "9"*64
        begin = checkpoint_reply_bytes(self.identity, challenge, claim)
        for other in (replace(claim, ticket="8"*64),
                      replace(claim, revision=1),
                      replace(claim, expected_digest="7"*64)):
            self.assertNotEqual(begin, checkpoint_reply_bytes(
                self.identity, challenge, other))
        self.assertNotEqual(begin, checkpoint_reply_bytes(
            self.identity, challenge, claim, successor="2"*64))
        self.assertNotEqual(begin, checkpoint_reply_bytes(
            replace(self.identity, generation=2), challenge, claim))
