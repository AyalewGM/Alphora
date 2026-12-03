"""Dual evidence with a separate durable fixture, not operational storage.

The fixture has an explicitly enrolled attempt, a pending reservation, and
a monotonic terminal record. Synthetic proof oracles are not cryptography.
No real writer fencing or cross-domain recovery is claimed.
"""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_checkpoint_retained_outcome import (
    RetainedTerminalOutcomeInspector, retained_terminal_outcome_bytes,
)
from alphora.session_checkpoint_terminal_outcome import terminal_outcome_bytes
from test_session_checkpoint_terminal_seal_reference import (
    IDENTITY, WITNESS, ATTEMPT, CLAIM, SUCCESSOR, ABORTED, COMMITTED,
)

RETENTION = "f"*64
# Fixed challenge encodes enrollment only, never a proof challenge.
ENROLLMENT_CHALLENGE = "0"*64


def enrollment_bytes(args):
    identity, provider, retention, attempt, _, claim, phase, successor = args
    from alphora.session_checkpoint_terminal_outcome import TerminalOutcome
    return retained_terminal_outcome_bytes(
        identity, provider, retention, attempt, ENROLLMENT_CHALLENGE,
        claim, phase, successor, TerminalOutcome("ABORTED", claim.expected_digest))


ENROLLED = (IDENTITY, WITNESS, RETENTION, ATTEMPT, ENROLLMENT_CHALLENGE,
            CLAIM, "PREPARED", SUCCESSOR)


class RetentionFixture:
    def __init__(self, path):
        self.path = path
        self.proofs = set()

    def connect(self):
        # Never implicitly create or enroll a missing database.
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)

    def _row(self, db, args):
        row = db.execute(
            "SELECT enrollment,outcome,digest FROM retained WHERE attempt=?",
            (args[3],)).fetchone()
        if row is None:
            raise ValueError("RETENTION_NOT_ENROLLED")
        if row[0] != enrollment_bytes(args):
            raise ValueError("RETENTION_ENROLLMENT_MISMATCH")
        return row[1:]

    def seal(self, outcome, *, args=ENROLLED):
        retained_terminal_outcome_bytes(*args, outcome)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, args)
            desired = (outcome.outcome, outcome.final_digest)
            if row == desired:
                return
            if row != ("PENDING", None):
                raise ValueError("RETENTION_CONFLICT")
            db.execute("UPDATE retained SET outcome=?,digest=? WHERE attempt=?",
                       (*desired, args[3]))

    def prove(self, args, outcome):
        message = retained_terminal_outcome_bytes(*args, outcome)
        # Immutable PREPARED enrollment; no implicit phase migration.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, args)
            if row != (outcome.outcome, outcome.final_digest):
                raise ValueError("RETENTION_NOT_SEALED")
            proof = b"synthetic-retention"
            self.proofs.add((args[2], message, proof))
        return proof

    def verify(self, witness, message, proof):
        return (witness, message, proof) in self.proofs


class Transport:
    def __init__(self, retention):
        self.retention = retention
        self.outcome = ABORTED
        self.proofs = set()
        self.reply = None
        self.replay = False
        self.omit_retention = False

    def inspect_retained_terminal_outcome(self, *args):
        if self.replay:
            return self.reply
        identity, provider, _, attempt, challenge, claim, phase, successor = args
        message = terminal_outcome_bytes(identity, provider, attempt, challenge,
                                         claim, phase, successor, self.outcome)
        proof = b"synthetic-provider"
        self.proofs.add((provider, message, proof))
        retained = (None if self.omit_retention else
                    self.retention.prove(args, self.outcome))
        self.reply = self.outcome, proof, retained
        return self.reply

    def verify(self, witness, message, proof):
        return (witness, message, proof) in self.proofs


class RetainedTerminalOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "retention.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE retained (attempt TEXT PRIMARY KEY, enrollment BLOB NOT NULL, outcome TEXT NOT NULL, digest TEXT)")
            db.execute("INSERT INTO retained VALUES (?, ?, 'PENDING', NULL)",
                       (ATTEMPT, enrollment_bytes(ENROLLED)))
        self.retention = RetentionFixture(self.path)
        self.transport = Transport(self.retention)

    def inspector(self, **overrides):
        args = dict(pinned_identity=IDENTITY, pinned_provider_witness=WITNESS,
                    pinned_retention_witness=RETENTION,
                    verify_provider=self.transport.verify,
                    verify_retention=self.retention.verify)
        args.update(overrides)
        return RetainedTerminalOutcomeInspector(self.transport, **args)

    def inspect(self, inspector=None, **overrides):
        args = dict(attempt=ATTEMPT, claim=CLAIM, phase="PREPARED",
                    intended_successor=SUCCESSOR, observed_digest=CLAIM.expected_digest)
        args.update(overrides)
        return (inspector or self.inspector()).inspect(**args)

    def test_pending_reservation_is_not_terminal_proof(self):
        with self.assertRaisesRegex(ValueError, "RETENTION_NOT_SEALED"):
            self.inspect()
        self.retention.seal(ABORTED)
        self.assertEqual(self.inspect(), ABORTED)

    def test_cold_retention_rejects_contradictory_provider_outcome(self):
        self.retention.seal(ABORTED)
        self.retention = RetentionFixture(self.path)
        self.transport = Transport(self.retention)
        self.assertEqual(self.inspect(), ABORTED)
        self.transport.outcome = COMMITTED
        with self.assertRaisesRegex(ValueError, "RETENTION_NOT_SEALED"):
            self.inspect(observed_digest=SUCCESSOR)
        with self.assertRaisesRegex(ValueError, "RETENTION_CONFLICT"):
            self.retention.seal(COMMITTED)

    def test_provider_proof_alone_cannot_satisfy_retention(self):
        self.retention.seal(ABORTED)
        self.transport.omit_retention = True
        with self.assertRaisesRegex(ValueError, "RETENTION_UNAUTHENTICATED"):
            self.inspect()

    def test_missing_store_does_not_implicitly_enroll(self):
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.inspect()
        self.assertFalse(self.path.exists())

    def test_fresh_challenge_and_strict_distinct_verifiers(self):
        self.retention.seal(ABORTED)
        self.inspect()
        self.transport.replay = True
        with self.assertRaisesRegex(ValueError, "OUTCOME_UNAUTHENTICATED"):
            self.inspect()
        self.transport.replay = False
        with self.assertRaisesRegex(ValueError, "RETENTION_UNAUTHENTICATED"):
            self.inspect(self.inspector(verify_retention=lambda *_: 1))
        for witness in (WITNESS, IDENTITY.gate_identity_digest,
                        IDENTITY.authority_id):
            with self.assertRaisesRegex(ValueError, "RETENTION_WITNESS_NOT_DISTINCT"):
                self.inspector(pinned_retention_witness=witness)

    def test_seal_rejects_foreign_attempt_and_observed_state(self):
        self.retention.seal(COMMITTED)
        self.transport.outcome = COMMITTED
        self.assertEqual(self.inspect(observed_digest=SUCCESSOR), COMMITTED)
        with self.assertRaisesRegex(ValueError, "RETENTION_NOT_ENROLLED"):
            self.inspect(attempt="9"*64, observed_digest=SUCCESSOR)
        with self.assertRaisesRegex(ValueError, "OUTCOME_OBSERVATION_MISMATCH"):
            self.inspect()

    def test_fresh_signatures_reject_altered_durable_enrollment(self):
        self.retention.seal(ABORTED)
        self.retention = RetentionFixture(self.path)
        self.transport = Transport(self.retention)
        for changes in (
            {"claim": replace(CLAIM, revision=1)},
            {"claim": replace(CLAIM, ticket="9"*64)},
            {"intended_successor": "8"*64},
            {"phase": "BOUND", "intended_successor": None},
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
                    self.inspect(**changes)
        for identity in (replace(IDENTITY, generation=2),
                         replace(IDENTITY, account_digest="9"*64),
                         replace(IDENTITY, enrollment_digest="8"*64)):
            with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
                self.inspect(self.inspector(pinned_identity=identity))
        with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
            self.inspect(self.inspector(pinned_provider_witness="9"*64))
        with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
            self.inspect(self.inspector(pinned_retention_witness="9"*64))
        self.assertFalse(self.retention.proofs)
        self.assertEqual(self.inspect(), ABORTED)

    def test_altered_enrollment_cannot_seal_pending_attempt(self):
        altered = list(ENROLLED)
        altered[5] = replace(CLAIM, revision=1)
        with self.assertRaisesRegex(ValueError, "RETENTION_ENROLLMENT_MISMATCH"):
            self.retention.seal(ABORTED, args=altered)
        with self.assertRaisesRegex(ValueError, "RETENTION_NOT_SEALED"):
            self.inspect()
        self.retention.seal(ABORTED)
        self.assertEqual(self.inspect(), ABORTED)

    def test_restored_pending_store_cannot_issue_terminal_proof(self):
        snapshot = self.path.read_bytes()
        self.retention.seal(ABORTED)
        self.assertEqual(self.inspect(), ABORTED)
        self.path.write_bytes(snapshot)
        self.retention = RetentionFixture(self.path)
        self.transport = Transport(self.retention)
        with self.assertRaisesRegex(ValueError, "RETENTION_NOT_SEALED"):
            self.inspect()
        self.assertFalse(self.retention.proofs)
        # Restoring the authority itself still requires an external floor.

    def test_retention_transcript_changes_with_claim_and_challenge(self):
        args = [IDENTITY, WITNESS, RETENTION, ATTEMPT, "5"*64,
                CLAIM, "PREPARED", SUCCESSOR, ABORTED]
        original = retained_terminal_outcome_bytes(*args)
        for index, value in ((3, "6"*64), (4, "7"*64),
                             (5, replace(CLAIM, revision=1)),
                             (7, "8"*64), (2, "0"*64)):
            changed = args.copy()
            changed[index] = value
            self.assertNotEqual(retained_terminal_outcome_bytes(*changed), original)


if __name__ == "__main__":
    unittest.main()
