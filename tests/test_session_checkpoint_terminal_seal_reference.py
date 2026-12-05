"""Offline all-writer terminal-seal reference, not operational OMS code.

The financial mutation and its terminal decision share one SQLite transaction.
A separately retained *test pin* detects restoration before any new writer or
proof is admitted. This fixture does not provide independent administration,
an atomic cross-domain pin update, or permission to resume execution.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_checkpoint_terminal_outcome import (
    TerminalOutcome, TerminalOutcomeInspector, terminal_outcome_bytes,
)

IDENTITY = CombinedCheckpointIdentity("a"*64, "b"*64, 1, "c"*64, "d"*64)
WITNESS = "e"*64
ATTEMPT = "3"*64
CLAIM = CheckpointTicket("1"*64, 0, "2"*64)
SUCCESSOR = "4"*64
ABORTED = TerminalOutcome("ABORTED", CLAIM.expected_digest)
COMMITTED = TerminalOutcome("COMMITTED", SUCCESSOR)


class SealReference:
    """Single enrolled attempt; all fixture writers use the same write fence.

    The externally retained pin is an explicit fixture input, not data
    recovered from the provider. No automatic enrollment on reopen.
    """
    def __init__(self, path, *, pin=None):
        self.path, self.pin = path, pin
        self.proofs = set()

    @contextmanager
    def locked(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT digest,halted FROM financial WHERE id=1").fetchone()
            terminal = db.execute(
                "SELECT attempt,outcome,digest FROM terminal WHERE id=1").fetchone()
            if row is None or row[1] != 1:
                raise ValueError("SEAL_STATE")
            if terminal is None:
                if row[0] != CLAIM.expected_digest or self.pin is not None:
                    raise ValueError("SEAL_RESTORE")
            else:
                outcome = TerminalOutcome(terminal[1], terminal[2])
                if (terminal[0] != ATTEMPT or outcome not in (ABORTED, COMMITTED)
                        or row[0] != outcome.final_digest):
                    raise ValueError("SEAL_STATE")
                if self.pin is not None and outcome != self.pin:
                    raise ValueError("SEAL_RESTORE")
            yield db, row, terminal

    def decide(self, outcome, *, before_commit=None):
        if outcome not in (ABORTED, COMMITTED):
            raise ValueError("SEAL_OUTCOME")
        with self.locked() as (db, _, terminal):
            if terminal is not None:
                if terminal != (ATTEMPT, outcome.outcome, outcome.final_digest):
                    raise ValueError("SEAL_CONFLICT")
                return outcome
            if outcome == COMMITTED:
                db.execute("UPDATE financial SET digest=? WHERE id=1",
                           (outcome.final_digest,))
            db.execute("INSERT INTO terminal VALUES (1,?,?,?)",
                       (ATTEMPT, outcome.outcome, outcome.final_digest))
            if before_commit is not None:
                before_commit()
        return outcome

    def inspect_terminal_outcome(self, identity, witness, attempt, challenge,
                                 claim, phase, successor):
        if (identity, witness, attempt, claim, phase, successor) != (
                IDENTITY, WITNESS, ATTEMPT, CLAIM, "PREPARED", SUCCESSOR):
            raise ValueError("SEAL_FOREIGN_ATTEMPT")
        with self.locked() as (_, _, terminal):
            if terminal is None:
                raise ValueError("SEAL_MISSING")
            outcome = TerminalOutcome(terminal[1], terminal[2])
            # Only a synthetic proof oracle. No key or external service.
            message = terminal_outcome_bytes(identity, witness, attempt,
                challenge, claim, phase, successor, outcome)
            proof = b"fixture-only"
            self.proofs.add((witness, message, proof))
            return outcome, proof

    def verify(self, witness, message, proof):
        return (witness, message, proof) in self.proofs


class TerminalSealReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "provider.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE financial (id INTEGER PRIMARY KEY, digest TEXT, halted INTEGER)")
            db.execute("CREATE TABLE terminal (id INTEGER PRIMARY KEY, attempt TEXT UNIQUE, outcome TEXT, digest TEXT)")
            db.execute("INSERT INTO financial VALUES (1,?,1)", (CLAIM.expected_digest,))
        self.before = self.path.read_bytes()

    def observe(self, store, expected):
        inspector = TerminalOutcomeInspector(store, pinned_identity=IDENTITY,
            pinned_provider_witness=WITNESS, verify_proof=store.verify)
        return inspector.inspect(attempt=ATTEMPT, claim=CLAIM,
            phase="PREPARED", intended_successor=SUCCESSOR,
            observed_digest=expected.final_digest)

    def assert_state(self, expected):
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT digest,halted FROM financial").fetchall(),
                             [(expected.final_digest, 1)])
            self.assertEqual(db.execute("SELECT attempt,outcome,digest FROM terminal").fetchall(),
                             [(ATTEMPT, expected.outcome, expected.final_digest)])

    def test_abort_seal_blocks_late_commit_after_cold_restart(self):
        self.assertEqual(SealReference(self.path).decide(ABORTED), ABORTED)
        cold = SealReference(self.path, pin=ABORTED)
        with self.assertRaisesRegex(ValueError, "SEAL_CONFLICT"):
            cold.decide(COMMITTED)
        self.assertEqual(cold.decide(ABORTED), ABORTED)
        self.assertEqual(self.observe(cold, ABORTED), ABORTED)
        self.assert_state(ABORTED)

    def test_committed_seal_blocks_contradictory_abort(self):
        SealReference(self.path).decide(COMMITTED)
        cold = SealReference(self.path, pin=COMMITTED)
        with self.assertRaisesRegex(ValueError, "SEAL_CONFLICT"):
            cold.decide(ABORTED)
        self.assertEqual(self.observe(cold, COMMITTED), COMMITTED)
        self.assert_state(COMMITTED)

    def test_competing_terminal_writers_only_one_wins(self):
        barrier = Barrier(2)
        def compete(outcome):
            barrier.wait(timeout=5)
            try:
                return SealReference(self.path).decide(outcome)
            except ValueError as exc:
                self.assertEqual(str(exc), "SEAL_CONFLICT")
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, (ABORTED, COMMITTED)))
        winners = [outcome for outcome in results if outcome is not None]
        self.assertEqual(len(winners), 1)
        self.assert_state(winners[0])

    def test_failed_precommit_does_not_create_terminal_evidence(self):
        def fail():
            raise RuntimeError("before durable commit")
        with self.assertRaisesRegex(RuntimeError, "before durable commit"):
            SealReference(self.path).decide(COMMITTED, before_commit=fail)
        cold = SealReference(self.path)
        with self.assertRaisesRegex(ValueError, "SEAL_MISSING"):
            self.observe(cold, ABORTED)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT digest,halted FROM financial").fetchall(),
                             [(CLAIM.expected_digest, 1)])
            self.assertEqual(db.execute("SELECT count(*) FROM terminal").fetchone(), (0,))

    def test_restore_before_seal_rejected_using_independent_test_pin(self):
        SealReference(self.path).decide(ABORTED)
        # All connections are closed. Restore the earlier, internally valid DB.
        self.path.write_bytes(self.before)
        cold = SealReference(self.path, pin=ABORTED)
        with self.assertRaisesRegex(ValueError, "SEAL_RESTORE"):
            cold.decide(COMMITTED)
        with self.assertRaisesRegex(ValueError, "SEAL_RESTORE"):
            self.observe(cold, ABORTED)

    def test_missing_pin_is_not_rollback_resistance(self):
        SealReference(self.path).decide(ABORTED)
        self.path.write_bytes(self.before)
        # Negative control: local storage alone cannot know this is a restore.
        # This is precisely why the reference is NOT an operational witness.
        self.assertEqual(SealReference(self.path).decide(COMMITTED), COMMITTED)
        self.assert_state(COMMITTED)


if __name__ == "__main__":
    unittest.main()
