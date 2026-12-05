"""Synthetic authentication only; no real trust infrastructure."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest

from alphora.session_checkpoint_authenticated_floor import (
    AuthenticatedRetentionFloor, floor_message,
)
from alphora.session_checkpoint_retention_cas_reference import (
    ReferenceRetentionCAS, _stored_state,
)
from alphora.session_checkpoint_retention_transition import (
    RetentionEnrollment, bound_reservation, prepare_retention,
)
from test_session_checkpoint_terminal_seal_reference import (
    IDENTITY, WITNESS, ATTEMPT, CLAIM, SUCCESSOR,
)

RETENTION = "f" * 64


def proof_for(message):
    # Deterministic synthetic test oracle, NOT a signature scheme.
    return sha256(b"test-only floor transcript" + message).digest()


class Witness:
    def __init__(self, state):
        self.state = state
        self.cached = None
        self.replay = False

    def inspect_floor(self, enrollment, challenge):
        if self.replay:
            return self.cached
        self.cached = (self.state, proof_for(
            floor_message(enrollment, challenge, self.state)))
        return self.cached


class AuthenticatedFloorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "local.sqlite"
        self.enrollment = RetentionEnrollment(
            IDENTITY, WITNESS, RETENTION, ATTEMPT, CLAIM)
        self.bound = bound_reservation(self.enrollment)
        self.prepared = prepare_retention(self.bound, self.bound, SUCCESSOR)
        self.store = ReferenceRetentionCAS.provision_reference(
            self.path, pinned_identity=IDENTITY)
        self.store.reserve_reference(self.enrollment)
        self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        self.witness = Witness(self.prepared)

    def inspector(self, **kwargs):
        options = dict(pinned_identity=IDENTITY, pinned_provider=WITNESS,
                       pinned_retention=RETENTION,
                       verify=lambda witness, message, proof:
                       witness == RETENTION and proof == proof_for(message))
        options.update(kwargs)
        return AuthenticatedRetentionFloor(self.witness, **options)

    def test_consistent_rollback_after_cold_restart_rejected(self):
        self.assertEqual(self.inspector().inspect(self.store, self.enrollment),
                         self.prepared)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE retained SET state=?", (_stored_state(self.bound),))
        reopened = ReferenceRetentionCAS(self.path, pinned_identity=IDENTITY)
        with self.assertRaisesRegex(ValueError, "FLOOR_LOCAL_MISMATCH"):
            self.inspector().inspect(reopened, self.enrollment)
        self.assertEqual(reopened.read(self.enrollment), self.bound.canonical())

    def test_stale_authenticated_reply_and_untrusted_verifier_rejected(self):
        self.inspector().inspect(self.store, self.enrollment)
        self.witness.replay = True
        with self.assertRaisesRegex(ValueError, "FLOOR_UNAUTHENTICATED"):
            self.inspector().inspect(self.store, self.enrollment)
        self.witness.replay = False
        with self.assertRaisesRegex(ValueError, "FLOOR_UNAUTHENTICATED"):
            self.inspector(verify=lambda *_: 1).inspect(self.store, self.enrollment)

    def test_foreign_claim_and_alias_rejected(self):
        with self.assertRaisesRegex(ValueError, "FLOOR_WITNESS"):
            self.inspector(pinned_retention=WITNESS)
        for changed in (replace(self.enrollment, attempt="9" * 64),
                        replace(self.enrollment, retention="8" * 64)):
            with self.assertRaisesRegex(ValueError, "FLOOR_ENROLLMENT"):
                self.inspector().inspect(self.store, changed)

    def test_local_ahead_or_missing_is_not_repaired(self):
        self.witness.state = self.bound
        with self.assertRaisesRegex(ValueError, "FLOOR_LOCAL_MISMATCH"):
            self.inspector().inspect(self.store, self.enrollment)
        self.assertEqual(self.store.read(self.enrollment), self.prepared.canonical())
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM retained")
        with self.assertRaisesRegex(ValueError, "ADMISSION_MISSING"):
            self.inspector().inspect(self.store, self.enrollment)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM retained").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
