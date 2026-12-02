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
