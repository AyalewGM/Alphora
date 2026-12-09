"""Synthetic checkpoint wrapper tests; two files, not independent trust."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from secrets import token_hex

from alphora.session_authority_checkpoint_admission import (
    CheckpointGuardedProviderStore, CheckpointTicket,
)


from alphora.session_provider_transaction import SQLiteCheckpointProviderStore
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_checkpoint_proof_gate import (
    ProofBoundCheckpointGate, checkpoint_reply_bytes,
)
from test_session_checkpoint_proof_gate import FixtureProofs


class Store:
    def __init__(self, path, *, provision=False, lost_reply=False):
        self.path = path
        self.lost_reply = lost_reply
        if provision:
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE state (clock INTEGER, halted INTEGER)")
                db.execute("INSERT INTO state VALUES (0,0)")

    @contextmanager
    def transaction(self):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            class Tx:
                def checkpoint_digest(self):
                    rows = db.execute("SELECT clock,halted FROM state").fetchall()
                    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

                def halt(self):
                    db.execute("UPDATE state SET clock=1, halted=1")

                def tick(self):
                    db.execute("UPDATE state SET clock=clock+1")
            yield Tx()
        if self.lost_reply:
            raise RuntimeError("provider commit reply lost")


class Gate:
    def __init__(self, path, authority, *, initial=None, lost_reply=False):
        self.path = path
        self.lost_reply = lost_reply
        if initial is not None:
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE gate (authority TEXT PRIMARY KEY, "
                           "rev INTEGER, digest TEXT, ticket TEXT)")
                db.execute("INSERT INTO gate VALUES (?,0,?,NULL)", (authority, initial))

    def begin_checkpoint(self, authority_id):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT rev,digest,ticket FROM gate WHERE authority=?",
                             (authority_id,)).fetchone()
            if row is None or row[2] is not None:
                raise ValueError("ADMISSION_BLOCKED")
            claim = CheckpointTicket(token_hex(32), row[0], row[1])
            claim.validate()
            db.execute("UPDATE gate SET ticket=? WHERE authority=?",
                       (claim.ticket, authority_id))
        return claim

    def confirm_checkpoint(self, authority_id, claim, successor_digest):
        with sqlite3.connect(self.path) as db:
            count = db.execute("UPDATE gate SET rev=rev+1,digest=?,ticket=NULL "
                               "WHERE authority=? AND rev=? AND digest=? AND ticket=?",
                               (successor_digest, authority_id, claim.revision,
                                claim.expected_digest, claim.ticket)).rowcount
        if self.lost_reply:
            raise RuntimeError("gate commit reply lost")
        return count == 1

    def state(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT rev,digest,ticket FROM gate").fetchone()


class CheckpointAdmissionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "provider.sqlite")
        self.gate_path = str(Path(directory.name) / "gate.sqlite")
        self.authority = "a" * 64
        self.store = Store(self.path, provision=True)
        with self.store.transaction() as tx:
            self.initial = tx.checkpoint_digest()
        self.gate = Gate(self.gate_path, self.authority, initial=self.initial)

    def wrapper(self, *, store=None, gate=None):
        return CheckpointGuardedProviderStore(
            store or Store(self.path), gate or Gate(self.gate_path, self.authority),
            authority_id=self.authority)

    def restore_initial(self):
        # Restore an older valid logical state, not merely corrupt metadata.
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE state SET clock=0,halted=0")

    def test_clear_gate_rejects_restored_pre_halt_state_before_body(self):
        with self.wrapper().transaction() as tx:
            tx.halt()
        revision, digest, ticket = self.gate.state()
        self.assertEqual((revision, ticket), (1, None))
        self.assertNotEqual(digest, self.initial)
        self.restore_initial()
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper().transaction():
                self.fail("restored state admitted")
        after = self.gate.state()
        self.assertEqual(after[:2], (revision, digest))
        self.assertIsNotNone(after[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper().transaction():
                self.fail("pending claim admitted")

    def test_clock_only_mutation_and_noop_advance_checkpoint(self):
        with self.wrapper().transaction() as tx:
            tx.tick()
        revision, digest, ticket = self.gate.state()
        self.assertEqual((revision, ticket), (1, None))
        self.assertNotEqual(digest, self.initial)
        with self.wrapper().transaction():
            pass
        self.assertEqual(self.gate.state(), (2, digest, None))

    def test_provider_commit_reply_loss_keeps_prior_checkpoint_pending(self):
        with self.assertRaisesRegex(RuntimeError, "provider commit reply lost"):
            with self.wrapper(store=Store(self.path, lost_reply=True)).transaction() as tx:
                tx.halt()
        revision, digest, ticket = self.gate.state()
        self.assertEqual((revision, digest), (0, self.initial))
        self.assertIsNotNone(ticket)
        with self.store.transaction() as tx:
            self.assertNotEqual(tx.checkpoint_digest(), self.initial)
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper().transaction():
                self.fail("uncertain commit admitted")

    def test_gate_commit_reply_loss_never_reports_success_or_admits_restore(self):
        with self.assertRaisesRegex(RuntimeError, "gate commit reply lost"):
            with self.wrapper(gate=Gate(self.gate_path, self.authority,
                                        lost_reply=True)).transaction() as tx:
                tx.halt()
        revision, digest, ticket = self.gate.state()
        self.assertEqual((revision, ticket), (1, None))
        self.assertNotEqual(digest, self.initial)
        self.restore_initial()
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper().transaction():
                self.fail("restored state admitted after lost confirmation")

    def test_body_failure_never_releases_checkpoint(self):
        with self.assertRaisesRegex(RuntimeError, "body failure"):
            with self.wrapper().transaction() as tx:
                tx.halt()
                raise RuntimeError("body failure")
        self.assertEqual(self.gate.state()[:2], (0, self.initial))
        self.assertIsNotNone(self.gate.state()[2])
        with self.store.transaction() as tx:
            self.assertEqual(tx.checkpoint_digest(), self.initial)


class ActualProviderCheckpointIntegrationTests(unittest.TestCase):
    """Real restricted adapter + durable gate test double; not authentication."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "provider.sqlite"
        self.gate_path = Path(directory.name) / "gate.sqlite"
        self.authority = "b" * 64
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, "
                       "halted INTEGER NOT NULL CHECK(halted IN (0,1)))")
            db.execute("INSERT INTO state VALUES(1,0)")
            self.schema = tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        self.initial = self.digest()
        self.gate = Gate(self.gate_path, self.authority, initial=self.initial)

    def store(self):
        return SQLiteCheckpointProviderStore(self.path, expected_schema=self.schema)

    def digest(self):
        with self.store().transaction() as tx:
            return tx.checkpoint_digest()

    def wrapper(self, gate=None):
        return CheckpointGuardedProviderStore(
            self.store(), gate if gate is not None else self.gate,
            authority_id=self.authority)

    def test_actual_adapter_rejects_restored_pre_halt_checkpoint(self):
        with self.wrapper().transaction() as tx:
            tx.execute("UPDATE state SET halted=1 WHERE id=1")
        retained = self.gate.state()
        self.assertEqual(retained, (1, self.digest(), None))
        self.assertNotEqual(retained[1], self.initial)
        # Model restoration of a previous internally consistent provider image.
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE state SET halted=0 WHERE id=1")
        self.assertEqual(self.digest(), self.initial)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper().transaction():
                self.fail("restored pre-halt state entered operation")
        pending = self.gate.state()
        self.assertEqual(pending[:2], retained[:2])
        self.assertIsNotNone(pending[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper().transaction():
                self.fail("unresolved restore entered operation")
        self.assertEqual(self.gate.state(), pending)
        self.assertEqual(self.digest(), self.initial)

    def test_actual_adapter_process_death_between_commit_and_confirm(self):
        # Hard exit from the confirmation callback: provider commit has
        # returned, but the gate must remain pending across cold reopen.
        import subprocess
        import sys
        script = """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_session_authority_checkpoint_admission import Gate
from alphora.session_authority_checkpoint_admission import CheckpointGuardedProviderStore
from alphora.session_provider_transaction import SQLiteCheckpointProviderStore
import ast
class CrashGate(Gate):
    def confirm_checkpoint(self, authority_id, claim, successor_digest):
        os._exit(73)
path, gate_path, authority, schema = sys.argv[2:]
store = SQLiteCheckpointProviderStore(Path(path), expected_schema=ast.literal_eval(schema))
gate = CrashGate(Path(gate_path), authority)
with CheckpointGuardedProviderStore(store, gate, authority_id=authority).transaction() as tx:
    tx.execute("UPDATE state SET halted=1 WHERE id=1")
raise AssertionError("confirmation never invoked")
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(Path(__file__).resolve().parent),
             str(self.path), str(self.gate_path), self.authority, repr(self.schema)],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 73, child.stderr)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT halted FROM state").fetchall(), [(1,)])
        self.assertNotEqual(self.digest(), self.initial)
        reopened_gate = Gate(self.gate_path, self.authority)
        pending = reopened_gate.state()
        self.assertEqual(pending[:2], (0, self.initial))
        self.assertIsNotNone(pending[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper(reopened_gate).transaction():
                self.fail("uncertain commit entered operation")
        self.assertEqual(reopened_gate.state(), pending)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT halted FROM state").fetchall(), [(1,)])


class DurableProofTransport:
    """Synthetic proof oracle over the existing file-backed CAS test double.

    No credential, signature algorithm, operational authority or protection
    against restoration of both files is supplied by this fixture.
    """
    def __init__(self, gate, oracle, identity):
        self.gate, self.oracle, self.identity = gate, oracle, identity

    def begin(self, identity, challenge):
        if identity != self.identity:
            raise ValueError("FIXTURE_IDENTITY")
        claim = self.gate.begin_checkpoint(identity.authority_id)
        return claim, self.oracle.issue(identity, checkpoint_reply_bytes(
            identity, challenge, claim))

    def confirm(self, identity, challenge, claim, successor):
        if identity != self.identity:
            raise ValueError("FIXTURE_IDENTITY")
        if self.gate.confirm_checkpoint(
                identity.authority_id, claim, successor) is not True:
            raise ValueError("FIXTURE_CAS_FAILED")
        return self.oracle.issue(identity, checkpoint_reply_bytes(
            identity, challenge, claim, successor=successor))


class ProofBoundDurableRecoveryTests(unittest.TestCase):
    """Compose real provider, durable CAS fixture and proof-bound gate."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "provider.sqlite"
        self.gate_path = Path(directory.name) / "gate.sqlite"
        self.identity = CombinedCheckpointIdentity(
            "a"*64, "b"*64, 1, "c"*64, "d"*64)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, "
                       "halted INTEGER NOT NULL CHECK(halted IN (0,1)))")
            db.execute("INSERT INTO state VALUES(1,0)")
            self.schema = tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        self.initial = self.digest()
        Gate(self.gate_path, self.identity.authority_id, initial=self.initial)

    def digest(self):
        with SQLiteCheckpointProviderStore(
                self.path, expected_schema=self.schema).transaction() as tx:
            return tx.checkpoint_digest()

    def reopen(self, *, lost_reply=False, transport_class=DurableProofTransport):
        # New gate instance and proof oracle: no in-memory continuity pin
        # or cached challenge is carried over into a restarted client.
        durable_gate = Gate(self.gate_path, self.identity.authority_id,
                            lost_reply=lost_reply)
        oracle = FixtureProofs()
        transport = transport_class(durable_gate, oracle, self.identity)
        proof_gate = ProofBoundCheckpointGate(
            transport, pinned_identity=self.identity, verify_proof=oracle.verify)
        store = SQLiteCheckpointProviderStore(
            self.path, expected_schema=self.schema)
        return CheckpointGuardedProviderStore(
            store, proof_gate, authority_id=self.identity.authority_id)

    def state(self):
        return Gate(self.gate_path, self.identity.authority_id).state()

    def test_cold_client_lost_confirmation_rejects_restored_provider(self):
        with self.assertRaisesRegex(RuntimeError, "gate commit reply lost"):
            with self.reopen(lost_reply=True).transaction() as tx:
                tx.execute("UPDATE state SET halted=1 WHERE id=1")
        retained = self.state()
        self.assertEqual(retained, (1, self.digest(), None))
        self.assertNotEqual(retained[1], self.initial)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE state SET halted=0 WHERE id=1")
        self.assertEqual(self.digest(), self.initial)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.reopen().transaction():
                self.fail("restored provider entered operation")
        pending = self.state()
        self.assertEqual(pending[:2], retained[:2])
        self.assertIsNotNone(pending[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.reopen().transaction():
                self.fail("pending authority admitted after cold reopen")
        self.assertEqual(self.state(), pending)

    def test_cold_client_blocks_pending_after_provider_commit(self):
        class InterruptedTransport(DurableProofTransport):
            def confirm(self, identity, challenge, claim, successor):
                raise RuntimeError("confirmation interrupted before CAS")

        with self.assertRaisesRegex(RuntimeError, "confirmation interrupted"):
            with self.reopen(transport_class=InterruptedTransport).transaction() as tx:
                tx.execute("UPDATE state SET halted=1 WHERE id=1")
        pending = self.state()
        self.assertEqual(pending[:2], (0, self.initial))
        self.assertIsNotNone(pending[2])
        committed = self.digest()
        self.assertNotEqual(committed, self.initial)
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.reopen().transaction():
                self.fail("ambiguous commit entered operation")
        self.assertEqual(self.state(), pending)
        self.assertEqual(self.digest(), committed)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT halted FROM state").fetchall(), [(1,)])

    def test_competing_cold_client_blocked_in_commit_confirmation_gap(self):
        # Deterministic interleaving, not a thread stress test. The competing
        # client has no shared in-memory gate or provider transaction.
        case = self
        observed = []

        class InterleavedTransport(DurableProofTransport):
            def confirm(self, identity, challenge, claim, successor):
                # The provider has committed, but authority is still PENDING.
                pending = case.state()
                case.assertEqual(pending[:2], (0, case.initial))
                case.assertEqual(pending[2], claim.ticket)
                case.assertEqual(case.digest(), successor)
                case.assertNotEqual(successor, case.initial)
                with case.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
                    with case.reopen().transaction():
                        case.fail("competing client entered ambiguous state")
                case.assertEqual(case.state(), pending)
                case.assertEqual(case.digest(), successor)
                observed.append(successor)
                return super().confirm(identity, challenge, claim, successor)

        with self.reopen(transport_class=InterleavedTransport).transaction() as tx:
            tx.execute("UPDATE state SET halted=1 WHERE id=1")
        self.assertEqual(len(observed), 1)
        self.assertEqual(self.state(), (1, observed[0], None))
        # A separately reopened client is admitted only after confirmation;
        # the committed halt remains present, not reset on fresh admission.
        with self.reopen().transaction() as tx:
            self.assertEqual(tx.execute("SELECT halted FROM state"), ((1,),))
        self.assertEqual(self.state(), (2, observed[0], None))
        self.assertEqual(self.digest(), observed[0])
