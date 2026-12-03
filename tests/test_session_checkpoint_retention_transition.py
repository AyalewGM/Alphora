"""Pure transition and restore negative controls; no operational witness."""
from dataclasses import replace
import unittest

from alphora.session_checkpoint_retention_transition import (
    RetentionEnrollment, bound_reservation, prepare_retention, seal_retention,
    require_prepared_agreement, validate_retention_transition,
    require_matching_floor, require_enrollment_replay,
)
from test_session_checkpoint_terminal_seal_reference import (
    IDENTITY, WITNESS, ATTEMPT, CLAIM, SUCCESSOR, ABORTED, COMMITTED,
)

RETENTION = "f" * 64


class RetentionTransitionTests(unittest.TestCase):
    def setUp(self):
        self.enrollment = RetentionEnrollment(
            IDENTITY, WITNESS, RETENTION, ATTEMPT, CLAIM)
        self.bound = bound_reservation(self.enrollment)
        self.prepared = prepare_retention(self.bound, self.bound, SUCCESSOR)

    def test_bound_abort_without_successor_and_no_late_prepare(self):
        aborted = seal_retention(self.bound, self.bound, ABORTED)
        self.assertEqual(aborted.phase, "BOUND")
        self.assertIsNone(aborted.successor)
        self.assertIs(seal_retention(aborted, aborted, ABORTED), aborted)
        with self.assertRaisesRegex(ValueError, "RETENTION_TERMINAL_IMMUTABLE"):
            prepare_retention(aborted, aborted, SUCCESSOR)
        with self.assertRaises(ValueError):
            seal_retention(self.bound, self.bound, COMMITTED)

    def test_prepare_exact_replay_and_conflicting_successor(self):
        self.assertIs(prepare_retention(self.prepared, self.prepared, SUCCESSOR),
                      self.prepared)
        with self.assertRaisesRegex(ValueError, "RETENTION_PREPARE_CONFLICT"):
            prepare_retention(self.prepared, self.prepared, "8" * 64)
        with self.assertRaisesRegex(ValueError, "RETENTION_PREPARE_CONFLICT"):
            validate_retention_transition(self.prepared, self.prepared, self.bound)

    def test_terminal_states_immutable_and_exact_commit_replay(self):
        committed = seal_retention(self.prepared, self.prepared, COMMITTED)
        self.assertIs(seal_retention(committed, committed, COMMITTED), committed)
        with self.assertRaisesRegex(ValueError, "RETENTION_TERMINAL_IMMUTABLE"):
            seal_retention(committed, committed, ABORTED)
        aborted = seal_retention(self.prepared, self.prepared, ABORTED)
        with self.assertRaisesRegex(ValueError, "RETENTION_TERMINAL_IMMUTABLE"):
            seal_retention(aborted, aborted, COMMITTED)

    def test_restore_then_fresh_contradictory_reseal_rejected_by_floor(self):
        # Simulated independent floor survives restoration of the mutable
        # copy. This does NOT test a real independent store or signer.
        floor = seal_retention(self.prepared, self.prepared, ABORTED)
        with self.assertRaisesRegex(ValueError, "RETENTION_FLOOR_MISMATCH"):
            seal_retention(self.prepared, floor, COMMITTED)
        with self.assertRaisesRegex(ValueError, "RETENTION_FLOOR_MISMATCH"):
            prepare_retention(self.bound, floor, SUCCESSOR)
        with self.assertRaisesRegex(ValueError, "RETENTION_STATE_REQUIRED"):
            seal_retention(self.prepared, None, COMMITTED)
        # Negative control: supplying a rolled-back floor defeats pure
        # comparison, demonstrating the mandatory independent trust boundary.
        self.assertEqual(seal_retention(self.prepared, self.prepared, COMMITTED).terminal,
                         COMMITTED)

    def test_stale_bound_proof_and_direct_terminal_phase_jump_rejected(self):
        with self.assertRaisesRegex(ValueError, "RETENTION_FLOOR_MISMATCH"):
            require_matching_floor(self.bound, self.prepared)
        stale = seal_retention(self.bound, self.bound, ABORTED)
        with self.assertRaisesRegex(ValueError, "RETENTION_TERMINAL_PHASE_MISMATCH"):
            validate_retention_transition(self.prepared, self.prepared, stale)
        with self.assertRaisesRegex(ValueError, "RETENTION_TERMINAL_PHASE_MISMATCH"):
            validate_retention_transition(
                self.bound, self.bound, seal_retention(
                    self.prepared, self.prepared, COMMITTED))

    def test_enrollment_changes_rejected_before_transition(self):
        for changed in (
            replace(self.enrollment, attempt="9" * 64),
            replace(self.enrollment, claim=replace(CLAIM, revision=1)),
            replace(self.enrollment, claim=replace(CLAIM, ticket="9" * 64)),
            replace(self.enrollment, provider="9" * 64),
        ):
            with self.subTest(changed=changed):
                target = prepare_retention(
                    bound_reservation(changed), bound_reservation(changed), SUCCESSOR)
                with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
                    validate_retention_transition(self.bound, self.bound, target)

    def test_interrupted_prepare_orders_and_lost_acknowledgement(self):
        # Journal prepared first, retention still BOUND.
        with self.assertRaisesRegex(ValueError, "RETENTION_JOURNAL_PREPARE_MISMATCH"):
            require_prepared_agreement(self.bound, self.bound, self.enrollment,
                                       SUCCESSOR)
        # Retention prepared first; no valid durable journal successor yet.
        with self.assertRaises(ValueError):
            require_prepared_agreement(self.prepared, self.prepared, self.enrollment,
                                       None)
        with self.assertRaisesRegex(ValueError, "RETENTION_JOURNAL_PREPARE_MISMATCH"):
            require_prepared_agreement(self.prepared, self.prepared, self.enrollment,
                                       "8" * 64)
        # Matching durable state after a lost response can be inspected;
        # it still does not authorize a provider commit.
        self.assertIs(prepare_retention(self.prepared, self.prepared, SUCCESSOR),
                      self.prepared)
        require_prepared_agreement(self.prepared, self.prepared, self.enrollment,
                                   SUCCESSOR)

    def test_floor_ahead_or_behind_is_never_repaired_by_comparison(self):
        for local, floor in ((self.prepared, self.bound), (self.bound, self.prepared)):
            with self.assertRaisesRegex(ValueError, "RETENTION_FLOOR_MISMATCH"):
                prepare_retention(local, floor, SUCCESSOR)
        with self.assertRaisesRegex(ValueError, "RETENTION_STATE_REQUIRED"):
            prepare_retention(self.bound, None, SUCCESSOR)


    def test_witness_aliases_rejected_at_enrollment_boundary(self):
        for changes in (
            {"provider": IDENTITY.authority_id},
            {"provider": IDENTITY.gate_identity_digest},
            {"retention": IDENTITY.authority_id},
            {"retention": IDENTITY.gate_identity_digest},
            {"retention": WITNESS},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "WITNESS_NOT_DISTINCT"):
                bound_reservation(replace(self.enrollment, **changes))

    def test_logical_slot_collides_for_altered_claim_and_witnesses(self):
        self.assertIs(require_enrollment_replay(self.enrollment, self.enrollment),
                      self.enrollment)
        for changed in (
            replace(self.enrollment, claim=replace(CLAIM, revision=1)),
            replace(self.enrollment, claim=replace(CLAIM, ticket="9" * 64)),
            replace(self.enrollment, claim=replace(CLAIM, expected_digest="9" * 64)),
            replace(self.enrollment, provider="9" * 64),
            replace(self.enrollment, retention="9" * 64),
            replace(self.enrollment, identity=replace(IDENTITY, gate_identity_digest="9" * 64)),
            replace(self.enrollment, identity=replace(IDENTITY, enrollment_digest="9" * 64)),
        ):
            with self.subTest(changed=changed):
                self.assertEqual(changed.storage_slot(), self.enrollment.storage_slot())
                self.assertNotEqual(changed.key(), self.enrollment.key())
                with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
                    require_enrollment_replay(self.enrollment, changed)

    def test_slot_namespaces_and_missing_enrollment_fail_closed(self):
        for changed in (
            replace(self.enrollment, attempt="9" * 64),
            replace(self.enrollment, identity=replace(IDENTITY, account_digest="9" * 64)),
            replace(self.enrollment, identity=replace(IDENTITY, authority_id="9" * 64)),
            replace(self.enrollment, identity=replace(IDENTITY, generation=2)),
        ):
            with self.subTest(changed=changed):
                self.assertNotEqual(changed.storage_slot(), self.enrollment.storage_slot())
                with self.assertRaisesRegex(ValueError, "RETENTION_SLOT_MISMATCH"):
                    require_enrollment_replay(self.enrollment, changed)
        with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT"):
            require_enrollment_replay(None, self.enrollment)


if __name__ == "__main__":
    unittest.main()
