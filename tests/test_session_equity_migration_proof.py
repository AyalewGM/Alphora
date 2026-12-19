"""Synthetic proof fixtures only; no service authentication or runtime (#42)."""
from dataclasses import replace
import unittest

from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity_migration_proof import (
    GuardedMigrationPlan, ProofBoundGuardedMigration, migration_reply_bytes,
)


class Transport:
    """In-memory CAS fixture, not a durable authority."""
    def __init__(self, plan):
        self.plan = plan
        self.state = "CLEAR_V1"
        self.begin_calls = self.confirm_calls = 0
        self.response_plan = plan
        self.lose_confirmation = False

    def begin_migration(self, plan, challenge):
        self.begin_calls += 1
        if self.state != "CLEAR_V1" or plan != self.plan:
            raise ValueError("CAS_DENIED")
        self.state = "PENDING"
        return migration_reply_bytes(self.response_plan, challenge, phase="PENDING")

    def confirm_migration(self, plan, challenge):
        self.confirm_calls += 1
        if self.state != "PENDING" or plan != self.plan:
            raise ValueError("CAS_DENIED")
        self.state = "CLEAR_V2"
        if self.lose_confirmation:
            raise OSError("ambiguous confirmation")
        return migration_reply_bytes(self.response_plan, challenge, phase="CONFIRMED")


class MigrationProofTests(unittest.TestCase):
    def setUp(self):
        ident = CombinedCheckpointIdentity("a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.plan = GuardedMigrationPlan(ident, "e"*64, 4, "1"*64, "2"*64,
                                        "3"*64, "4"*64)

    def gate(self, transport):
        # Deliberately synthetic equality verifier, not cryptography.
        return ProofBoundGuardedMigration(
            transport, pinned_plan=self.plan,
            verify_proof=lambda identity, message, proof:
                identity == self.plan.identity.gate_identity_digest and
                message == proof)

    def test_exact_plan_and_one_shot_confirmation(self):
        t = Transport(self.plan)
        g = self.gate(t)
        self.assertEqual(g.begin(), self.plan)
        self.assertEqual(t.state, "PENDING")
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            g.begin()
        self.assertTrue(g.confirm(observed_successor_digest=self.plan.successor_digest))
        self.assertEqual(t.state, "CLEAR_V2")
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            g.confirm(observed_successor_digest=self.plan.successor_digest)
        self.assertEqual((t.begin_calls, t.confirm_calls), (1, 1))

    def test_wrong_identity_operation_revision_and_pins_poison_begin(self):
        for other in (
            replace(self.plan, identity=replace(self.plan.identity, generation=2)),
            replace(self.plan, operation_id="f"*64),
            replace(self.plan, revision=5),
            replace(self.plan, predecessor_schema_digest="5"*64),
            replace(self.plan, predecessor_digest="5"*64),
            replace(self.plan, successor_schema_digest="5"*64),
            replace(self.plan, successor_digest="5"*64),
        ):
            with self.subTest(other=other):
                t = Transport(self.plan)
                t.response_plan = other
                g = self.gate(t)
                with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
                    g.begin()
                with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
                    g.begin()
                self.assertEqual(t.state, "PENDING")
                self.assertEqual(t.begin_calls, 1)

    def test_mismatch_and_ambiguous_confirmation_never_retry(self):
        t = Transport(self.plan)
        g = self.gate(t)
        g.begin()
        with self.assertRaisesRegex(ValueError, "SUCCESSOR_MISMATCH"):
            g.confirm(observed_successor_digest="0"*64)
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            g.confirm(observed_successor_digest=self.plan.successor_digest)
        self.assertEqual((t.state, t.confirm_calls), ("PENDING", 0))
        # A new instance cannot bypass the fixture's pending CAS.
        with self.assertRaisesRegex(ValueError, "CAS_DENIED"):
            self.gate(t).begin()

        t = Transport(self.plan)
        t.lose_confirmation = True
        g = self.gate(t)
        g.begin()
        with self.assertRaises(OSError):
            g.confirm(observed_successor_digest=self.plan.successor_digest)
        self.assertEqual(t.state, "CLEAR_V2")
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            g.confirm(observed_successor_digest=self.plan.successor_digest)
        with self.assertRaisesRegex(ValueError, "CAS_DENIED"):
            self.gate(t).begin()
        self.assertEqual(t.confirm_calls, 1)

    def test_domain_and_challenge_separation_and_strict_revision(self):
        a = migration_reply_bytes(self.plan, "a"*64, phase="PENDING")
        self.assertNotEqual(a, migration_reply_bytes(self.plan, "b"*64, phase="PENDING"))
        self.assertNotEqual(a, migration_reply_bytes(self.plan, "a"*64, phase="CONFIRMED"))
        for bad in (True, -1, 2**63-1):
            with self.assertRaisesRegex(ValueError, "MIGRATION_REVISION"):
                replace(self.plan, revision=bad).fields()
