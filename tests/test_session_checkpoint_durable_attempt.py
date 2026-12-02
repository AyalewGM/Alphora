"""Durable correlated authority reference fixture, not operational trust.

SQLite CAS demonstrates atomic attempt/claim and confirmation retention across
cold connections. The proof oracle is synthetic; restoring this database
together with the provider is outside this fixture's safety guarantee.
"""
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_checkpoint_attempt import (
    CorrelatedCheckpointGate, CorrelatedIntentGuardedStore, attempt_reply_bytes,
)
from alphora.session_writer_fence import _digest
from alphora.session_checkpoint_recovery import RecoveryFinding
from test_session_authority_checkpoint_admission import Store
from test_session_checkpoint_proof_gate import FixtureProofs
import test_session_checkpoint_intent as intent_fixture


class DurableTransport:
    def __init__(self, path, identity, oracle, *, lost=None):
        self.path, self.identity, self.oracle = Path(path), identity, oracle
        self.lost = lost
        self.key = repr(identity.fields())

    def enroll(self, initial):
        # Explicit fixture setup only; never called by open/admission.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE gate (identity TEXT PRIMARY KEY, "
                       "revision INTEGER NOT NULL, digest TEXT NOT NULL, pending TEXT)")
            db.execute("CREATE TABLE attempts (attempt TEXT PRIMARY KEY, "
                       "ticket TEXT NOT NULL, revision INTEGER NOT NULL, "
                       "prior TEXT NOT NULL, successor TEXT)")
            db.execute("INSERT INTO gate VALUES (?,0,?,NULL)",
                       (self.key, _digest(initial)))

    @contextmanager
    def transaction(self, identity):
        if identity != self.identity:
            raise ValueError("FOREIGN_IDENTITY")
        uri = self.path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision,digest,pending FROM gate "
                             "WHERE identity=?", (self.key,)).fetchone()
            if row is None:
                raise ValueError("MISSING_ENROLLMENT")
            _digest(row[1])
            yield db, row

    def proof(self, attempt, challenge, claim, action, successor=None):
        return self.oracle.issue(self.identity, attempt_reply_bytes(
            self.identity, attempt, challenge, claim, action=action,
            successor=successor))

    def begin_attempt(self, identity, attempt, challenge):
        _digest(attempt)
        with self.transaction(identity) as (db, (rev, digest, pending)):
            if pending is not None:
                raise ValueError("PENDING")
            if db.execute("SELECT 1 FROM attempts WHERE attempt=?",
                          (attempt,)).fetchone():
                raise ValueError("ATTEMPT_REPLAY")
            claim = CheckpointTicket(attempt, rev, digest)
            claim.validate()
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,NULL)",
                       (attempt, claim.ticket, rev, digest))
            db.execute("UPDATE gate SET pending=? WHERE identity=?",
                       (attempt, self.key))
        if self.lost == "BEGIN":
            raise RuntimeError("BEGIN reply lost")
        return claim, self.proof(attempt, challenge, claim, "BEGIN")

    @staticmethod
    def pending_claim(db, row, attempt):
        rev, digest, pending = row
        if pending != attempt:
            raise ValueError("UNKNOWN_ATTEMPT")
        record = db.execute("SELECT ticket,revision,prior,successor FROM attempts "
                            "WHERE attempt=?", (attempt,)).fetchone()
        if record is None or record[1:] != (rev, digest, None):
            raise ValueError("INCONSISTENT_ATTEMPT")
        claim = CheckpointTicket(*record[:3])
        claim.validate()
        return claim

    def inspect_pending_attempt(self, identity, attempt, challenge):
        with self.transaction(identity) as (db, row):
            claim = self.pending_claim(db, row, attempt)
            return claim, self.proof(attempt, challenge, claim, "INSPECT_PENDING")

    def confirm_attempt(self, identity, attempt, challenge, claim, successor):
        _digest(successor)
        with self.transaction(identity) as (db, row):
            if self.pending_claim(db, row, attempt) != claim:
                raise ValueError("WRONG_CLAIM")
            db.execute("UPDATE attempts SET successor=? WHERE attempt=?",
                       (successor, attempt))
            db.execute("UPDATE gate SET revision=revision+1,digest=?,pending=NULL "
                       "WHERE identity=?", (successor, self.key))
        if self.lost == "CONFIRM":
            raise RuntimeError("CONFIRM reply lost")
        return self.proof(attempt, challenge, claim, "CONFIRM", successor)


    def inspect_confirmed_attempt(self, identity, attempt, challenge):
        with self.transaction(identity) as (db, (rev, digest, pending)):
            record = db.execute(
                "SELECT ticket,revision,prior,successor FROM attempts "
                "WHERE attempt=?", (attempt,)).fetchone()
            if record is None or record[3] is None:
                raise ValueError("UNKNOWN_CONFIRMED_ATTEMPT")
            claim = CheckpointTicket(*record[:3])
            claim.validate()
            successor = _digest(record[3])
            if pending is not None or rev != claim.revision + 1 or digest != successor:
                raise ValueError("NOT_CURRENT_CONFIRMED_ATTEMPT")
            return claim, successor, self.proof(
                attempt, challenge, claim, "INSPECT_CONFIRMED", successor)

    def snapshot(self):
        with self.transaction(self.identity) as (db, row):
            return row, db.execute(
                "SELECT attempt,ticket,revision,prior,successor FROM attempts "
                "ORDER BY revision").fetchall()


class DurableCorrelationTests(unittest.TestCase):
    setUp = intent_fixture.CheckpointIntentTests.setUp
    journal = intent_fixture.CheckpointIntentTests.journal
    digest = intent_fixture.CheckpointIntentTests.digest

    def provision(self):
        self.authority = Path(self.gate_path).with_name("correlated.sqlite")
        self.oracle = FixtureProofs()
        self.transport().enroll(self.initial)

    def transport(self, **kw):
        return DurableTransport(self.authority, self.identity, self.oracle, **kw)

    def adapter(self, **kw):
        return CorrelatedCheckpointGate(
            self.transport(**kw), pinned_identity=self.identity,
            verify_proof=self.oracle.verify)

    def wrapper(self, **kw):
        return CorrelatedIntentGuardedStore(
            Store(self.provider), self.adapter(**kw), self.journal(),
            pinned_identity=self.identity)

    def test_lost_begin_cold_inspection_and_no_admission(self):
        self.provision()
        with self.assertRaisesRegex(RuntimeError, "BEGIN reply lost"):
            with self.wrapper(lost="BEGIN").transaction():
                self.fail("provider entered")
        phase, attempt, *_ = self.journal().state()
        self.assertEqual(phase, "STARTED")
        claim = self.adapter().inspect_pending_attempt(self.identity, attempt)
        self.assertEqual(claim.expected_digest, self.initial)
        self.assertEqual(self.transport().snapshot(),
                         ((0, self.initial, attempt),
                          [(attempt, claim.ticket, 0, self.initial, None)]))
        with self.assertRaisesRegex(ValueError, "PENDING"):
            self.adapter().begin_attempt(self.identity, "f"*64)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("cold admission")
        self.assertEqual(self.digest(), self.initial)

    def test_lost_confirmation_retains_receipt_and_journal_quarantine(self):
        self.provision()
        with self.assertRaisesRegex(RuntimeError, "CONFIRM reply lost"):
            with self.wrapper(lost="CONFIRM").transaction() as tx:
                tx.halt()
        phase, attempt, ticket, rev, prior, successor = self.journal().state()
        self.assertEqual((phase, rev, prior, successor),
                         ("PREPARED", 0, self.initial, self.digest()))
        self.assertNotEqual(prior, successor)
        self.assertEqual(self.transport().snapshot(),
                         ((1, successor, None), [(attempt,ticket,rev,prior,successor)]))
        with self.assertRaisesRegex(ValueError, "UNKNOWN_ATTEMPT"):
            self.adapter().inspect_pending_attempt(self.identity, attempt)
        with self.assertRaisesRegex(ValueError, "ATTEMPT_REPLAY"):
            self.adapter().begin_attempt(self.identity, attempt)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("cold admission")

    def test_concurrent_begin_one_winner_and_exact_confirmation(self):
        self.provision()
        def begin(attempt):
            gate = self.adapter()
            try:
                return attempt, gate, gate.begin_attempt(self.identity, attempt)
            except ValueError as exc:
                self.assertEqual(str(exc), "PENDING")
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(begin, ("7"*64, "8"*64)))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        attempt, gate, claim = winners[0]
        before = self.transport().snapshot()
        with self.assertRaisesRegex(ValueError, "WRONG_CLAIM"):
            self.transport().confirm_attempt(self.identity, attempt, "9"*64,
                                             replace(claim, ticket="a"*64), self.initial)
        self.assertEqual(self.transport().snapshot(), before)
        # No-op checkpoint confirmation; provider digest is unchanged.
        self.assertTrue(gate.confirm_attempt(self.identity, attempt, claim, self.initial))
        self.assertEqual(self.transport().snapshot(),
                         ((1, self.initial, None),
                          [(attempt, claim.ticket, 0, self.initial, self.initial)]))

    def test_missing_authority_does_not_implicitly_initialize(self):
        self.provision()
        self.authority.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.adapter().begin_attempt(self.identity, "7"*64)
        self.assertFalse(self.authority.exists())

    def test_confirmed_inspection_is_read_only_and_rejects_restore(self):
        self.provision()
        with self.assertRaisesRegex(RuntimeError, "CONFIRM reply lost"):
            with self.wrapper(lost="CONFIRM").transaction() as tx:
                tx.halt()
        journal_before = self.journal().state()
        phase, attempt, ticket, rev, prior, successor = journal_before
        self.assertEqual(phase, "PREPARED")
        claim = CheckpointTicket(ticket, rev, prior)
        snapshot = self.transport().snapshot()
        gate = self.adapter()
        args = dict(original_claim=claim, intended_successor=successor,
                    provider_digest=self.digest())
        self.assertIs(gate.inspect_confirmed_attempt(self.identity, attempt, **args),
                      RecoveryFinding.CONFIRMED_MATCH)
        with self.assertRaisesRegex(ValueError, "RECOVERY_MISMATCH"):
            gate.inspect_confirmed_attempt(self.identity, attempt,
                                          **dict(args, provider_digest=prior))
        with self.assertRaisesRegex(ValueError, "RECOVERY_MISMATCH"):
            gate.inspect_confirmed_attempt(self.identity, attempt,
                                          **dict(args, original_claim=replace(claim, ticket="f"*64)))
        with self.assertRaisesRegex(ValueError, "UNKNOWN_CONFIRMED_ATTEMPT"):
            gate.inspect_confirmed_attempt(self.identity, "e"*64, **args)
        self.assertEqual(self.journal().state(), journal_before)
        self.assertEqual(self.transport().snapshot(), snapshot)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("inspection released quarantine")

    def test_confirmed_inspection_rejects_replay_and_historical_receipt(self):
        self.provision()
        gate = self.adapter()
        attempt = "1"*64
        claim = gate.begin_attempt(self.identity, attempt)
        self.assertTrue(gate.confirm_attempt(self.identity, attempt, claim, self.initial))
        transport = self.transport()
        reply = transport.inspect_confirmed_attempt(self.identity, attempt, "2"*64)
        args = dict(original_claim=claim, intended_successor=self.initial,
                    provider_digest=self.initial)
        replay = self.adapter()
        replay._transport.inspect_confirmed_attempt = lambda *unused: reply
        with self.assertRaisesRegex(ValueError, "UNAUTHENTICATED"):
            replay.inspect_confirmed_attempt(self.identity, attempt, **args)
        next_attempt = "3"*64
        next_claim = gate.begin_attempt(self.identity, next_attempt)
        with self.assertRaisesRegex(ValueError, "NOT_CURRENT_CONFIRMED_ATTEMPT"):
            self.adapter().inspect_confirmed_attempt(self.identity, attempt, **args)
        self.assertTrue(gate.confirm_attempt(self.identity, next_attempt, next_claim, self.initial))
        with self.assertRaisesRegex(ValueError, "NOT_CURRENT_CONFIRMED_ATTEMPT"):
            self.adapter().inspect_confirmed_attempt(self.identity, attempt, **args)


    def test_fenced_inspection_reads_current_provider_not_cached_digest(self):
        self.provision()
        with self.assertRaisesRegex(RuntimeError, "CONFIRM reply lost"):
            with self.wrapper(lost="CONFIRM").transaction() as tx:
                tx.halt()
        before = self.journal().state()
        _, attempt, ticket, rev, prior, successor = before
        gate = self.adapter()
        args = dict(original_claim=CheckpointTicket(ticket, rev, prior),
                    intended_successor=successor)
        self.assertIs(gate.inspect_confirmed_attempt_fenced(
            self.identity, attempt, provider_store=Store(self.provider), **args),
            RecoveryFinding.CONFIRMED_MATCH)
        with closing(sqlite3.connect(self.provider)) as db, db:
            db.execute("UPDATE state SET clock=0,halted=0")
        # Old diagnostic API can only check supplied evidence, not its freshness.
        self.assertIs(gate.inspect_confirmed_attempt(
            self.identity, attempt, provider_digest=successor, **args),
            RecoveryFinding.CONFIRMED_MATCH)
        with self.assertRaisesRegex(ValueError, "RECOVERY_MISMATCH"):
            gate.inspect_confirmed_attempt_fenced(
                self.identity, attempt, provider_store=Store(self.provider), **args)
        self.assertEqual(self.journal().state(), before)

    def test_fenced_inspection_excludes_provider_writer_through_verification(self):
        self.provision()
        with self.assertRaisesRegex(RuntimeError, "CONFIRM reply lost"):
            with self.wrapper(lost="CONFIRM").transaction() as tx:
                tx.halt()
        before = self.journal().state()
        _, attempt, ticket, rev, prior, successor = before
        verified = []
        def verify(key, message, proof):
            with closing(sqlite3.connect(self.provider, timeout=0)) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    db.execute("BEGIN IMMEDIATE")
            verified.append(True)
            return self.oracle.verify(key, message, proof)
        gate = CorrelatedCheckpointGate(self.transport(),
            pinned_identity=self.identity, verify_proof=verify)
        self.assertIs(gate.inspect_confirmed_attempt_fenced(
            self.identity, attempt, original_claim=CheckpointTicket(ticket, rev, prior),
            intended_successor=successor, provider_store=Store(self.provider)),
            RecoveryFinding.CONFIRMED_MATCH)
        self.assertEqual(verified, [True])
        self.assertEqual(self.digest(), successor)
        self.assertEqual(self.journal().state(), before)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("inspection released quarantine")

    def test_fenced_inspection_rejects_authority_advance_before_proof(self):
        self.provision()
        gate = self.adapter()
        attempt = "1"*64
        claim = gate.begin_attempt(self.identity, attempt)
        self.assertTrue(gate.confirm_attempt(self.identity, attempt, claim, self.initial))
        transport = self.transport()
        original = transport.inspect_confirmed_attempt
        def advance_then_inspect(*args):
            other = self.adapter()
            newer = other.begin_attempt(self.identity, "2"*64)
            self.assertTrue(other.confirm_attempt(self.identity, "2"*64, newer, self.initial))
            return original(*args)
        transport.inspect_confirmed_attempt = advance_then_inspect
        reader = CorrelatedCheckpointGate(transport,
            pinned_identity=self.identity, verify_proof=self.oracle.verify)
        with self.assertRaisesRegex(ValueError, "NOT_CURRENT_CONFIRMED_ATTEMPT"):
            reader.inspect_confirmed_attempt_fenced(
                self.identity, attempt, original_claim=claim,
                intended_successor=self.initial, provider_store=Store(self.provider))
        self.assertEqual(self.transport().snapshot()[0], (2, self.initial, None))
