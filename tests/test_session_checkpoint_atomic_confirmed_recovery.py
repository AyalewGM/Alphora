"""Offline reference: recover a CONFIRMED attempt under both write fences.

Only synthetic SQLite stores and proof oracle. Journal and authority share one
transaction domain here; no independently administered retention, production
recovery API, broker, or runner integration. Pending provider commits are not
handled by this reference.
"""
from contextlib import closing
from secrets import token_hex
import sqlite3
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_checkpoint_attempt import attempt_reply_bytes
from alphora.session_checkpoint_recovery import RecoveryFinding
from test_session_authority_checkpoint_admission import Store
from test_session_checkpoint_durable_attempt import DurableCorrelationTests
from test_session_checkpoint_intent import Journal


def recover_confirmed_reference(provider, authority, verify, *, before_commit=None):
    """Atomically complete the exact PREPARED journal row with current proof.

    All provider writers must obey the provider fence; all authority and
    journal writers must obey the single SQLite transaction. Neither is an
    established operational trust assumption. No provider mutation is made.
    """
    identity = authority.identity
    with Store(provider).transaction() as tx:
        observed = tx.checkpoint_digest()
        with authority.transaction(identity) as (db, (revision, digest, pending)):
            state = db.execute(
                "SELECT phase,attempt,ticket,revision,prior,successor FROM intent "
                "WHERE identity=?", (authority.key,)).fetchone()
            if state is None or state[0] != "PREPARED":
                raise ValueError("RECOVERY_NOT_PREPARED")
            _, attempt, ticket, rev, prior, successor = state
            claim = CheckpointTicket(ticket, rev, prior)
            claim.validate()
            record = db.execute(
                "SELECT ticket,revision,prior,successor FROM attempts WHERE attempt=?",
                (attempt,)).fetchone()
            if (record != (ticket, rev, prior, successor)
                    or pending is not None or revision != rev + 1
                    or digest != successor or observed != successor):
                raise ValueError("RECOVERY_MISMATCH")
            challenge = token_hex(32)
            message = attempt_reply_bytes(identity, attempt, challenge, claim,
                                          action="INSPECT_CONFIRMED", successor=successor)
            proof = authority.proof(attempt, challenge, claim,
                                    "INSPECT_CONFIRMED", successor)
            if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                    or verify(identity.gate_identity_digest, message, proof) is not True):
                raise ValueError("RECOVERY_UNAUTHENTICATED")
            count = db.execute(
                "UPDATE intent SET phase='COMPLETE' WHERE identity=? AND "
                "phase='PREPARED' AND attempt=? AND ticket=? AND revision=? "
                "AND prior=? AND successor=?",
                (authority.key, attempt, ticket, rev, prior, successor)).rowcount
            if count != 1:
                raise ValueError("RECOVERY_CAS")
            if before_commit is not None:
                before_commit()


class AtomicConfirmedRecoveryReferenceTests(unittest.TestCase):
    setUp = DurableCorrelationTests.setUp
    journal = DurableCorrelationTests.journal
    digest = DurableCorrelationTests.digest
    provision = DurableCorrelationTests.provision
    transport = DurableCorrelationTests.transport
    adapter = DurableCorrelationTests.adapter
    wrapper = DurableCorrelationTests.wrapper

    def prepared(self):
        self.provision()
        # Explicit fixture enrollment, with journal in authority's domain.
        self.journal_path = str(self.authority)
        Journal(self.journal_path, self.identity, enroll=True)
        with self.assertRaisesRegex(RuntimeError, "CONFIRM reply lost"):
            with self.wrapper(lost="CONFIRM").transaction() as tx:
                tx.halt()
        self.assertEqual(self.journal().state()[0], "PREPARED")
        return self.journal().state()

    def recover(self, **kw):
        return recover_confirmed_reference(self.provider, self.transport(),
                                           kw.pop("verify", self.oracle.verify), **kw)

    def assert_blocked(self, state):
        self.assertEqual(self.journal().state(), state)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("unresolved attempt admitted")

    def test_confirmed_recovery_holds_both_fences_and_preserves_halt(self):
        before = self.prepared()
        authority_before = self.transport().snapshot()
        def verify(key, message, proof):
            for path in (self.provider, self.authority):
                with closing(sqlite3.connect(path, timeout=0)) as db:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        db.execute("BEGIN IMMEDIATE")
            return self.oracle.verify(key, message, proof)
        self.recover(verify=verify)
        self.assertEqual(self.journal().state(), ("COMPLETE", *before[1:]))
        self.assertEqual(self.transport().snapshot(), authority_before)
        with self.assertRaisesRegex(ValueError, "RECOVERY_NOT_PREPARED"):
            self.recover()
        # Cold no-op admission, not permission to BUY or clear a halt.
        with self.wrapper().transaction() as tx:
            self.assertEqual(tx.checkpoint_digest(), before[-1])
        with closing(sqlite3.connect(self.provider)) as db:
            self.assertEqual(db.execute("SELECT clock,halted FROM state").fetchall(), [(1, 1)])
        self.assertEqual(self.digest(), before[-1])

    def test_provider_restore_after_successful_inspection_blocks_completion(self):
        before = self.prepared()
        _, attempt, ticket, rev, prior, successor = before
        finding = self.adapter().inspect_confirmed_attempt_fenced(
            self.identity, attempt, original_claim=CheckpointTicket(ticket, rev, prior),
            intended_successor=successor, provider_store=Store(self.provider))
        self.assertIs(finding, RecoveryFinding.CONFIRMED_MATCH)
        with closing(sqlite3.connect(self.provider)) as db, db:
            db.execute("UPDATE state SET clock=0,halted=0")
        with self.assertRaisesRegex(ValueError, "RECOVERY_MISMATCH"):
            self.recover()
        self.assert_blocked(before)

    def test_authority_advance_with_same_digest_blocks_completion(self):
        before = self.prepared()
        gate = self.adapter()
        attempt = "f"*64
        claim = gate.begin_attempt(self.identity, attempt)
        self.assertTrue(gate.confirm_attempt(self.identity, attempt, claim, before[-1]))
        with self.assertRaisesRegex(ValueError, "RECOVERY_MISMATCH"):
            self.recover()
        self.assert_blocked(before)
        self.assertEqual(self.digest(), before[-1])

    def test_bad_proof_and_failed_commit_leave_prepared(self):
        before = self.prepared()
        authority_before = self.transport().snapshot()
        with self.assertRaisesRegex(ValueError, "RECOVERY_UNAUTHENTICATED"):
            self.recover(verify=lambda *_: False)
        self.assert_blocked(before)
        def fail():
            raise RuntimeError("injected precommit failure")
        with self.assertRaisesRegex(RuntimeError, "injected precommit failure"):
            self.recover(before_commit=fail)
        self.assert_blocked(before)
        self.assertEqual(self.transport().snapshot(), authority_before)
        self.assertEqual(self.digest(), before[-1])
