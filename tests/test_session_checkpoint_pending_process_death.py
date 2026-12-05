"""Hard process-death evidence for the synthetic positive-receipt recovery path.

No operational recovery or independent storage is established by these tests.
"""
from contextlib import closing
import multiprocessing
import os
import sqlite3
import unittest

from alphora.session_checkpoint_attempt import (
    CorrelatedCheckpointGate, CorrelatedIntentGuardedStore,
)
import test_session_checkpoint_durable_attempt as durable
import test_session_checkpoint_pending_recovery as pending
from test_session_checkpoint_proof_gate import FixtureProofs

EXIT = 78


def _die():
    os._exit(EXIT)


def _recover_worker(provider, authority_path, identity, stage):
    oracle = FixtureProofs()
    authority = durable.DurableTransport(authority_path, identity, oracle)
    pending.recover_pending_reference(
        provider, authority, oracle.verify,
        before_commit=_die if stage == "BEFORE_RECOVERY_COMMIT" else None)
    if stage == "AFTER_RECOVERY_COMMIT":
        _die()


def _receipt_worker(provider, authority_path, identity, stage):
    oracle = FixtureProofs()

    class CrashJournal(durable.intent_fixture.Journal):
        def prepare(self, *args):
            result = super().prepare(*args)
            if result is True and stage == "PREPARED_NO_RECEIPT":
                _die()
            return result

    journal = CrashJournal(str(authority_path), identity)
    authority = durable.DurableTransport(authority_path, identity, oracle)
    gate = CorrelatedCheckpointGate(authority, pinned_identity=identity,
                                    verify_proof=oracle.verify)
    store = CorrelatedIntentGuardedStore(
        pending.ReceiptStore(provider, journal), gate, journal,
        pinned_identity=identity)
    with store.transaction() as tx:
        tx.tick()
        if stage == "BOUND_NO_RECEIPT":
            _die()


class PendingRecoveryProcessDeathTests(unittest.TestCase):
    setUp = pending.PendingRecoveryReferenceTests.setUp
    journal = pending.PendingRecoveryReferenceTests.journal
    digest = pending.PendingRecoveryReferenceTests.digest
    provision = pending.PendingRecoveryReferenceTests.provision
    transport = pending.PendingRecoveryReferenceTests.transport
    adapter = pending.PendingRecoveryReferenceTests.adapter
    wrapper = pending.PendingRecoveryReferenceTests.wrapper
    setup_receipts = pending.PendingRecoveryReferenceTests.setup_receipts
    guarded = pending.PendingRecoveryReferenceTests.guarded
    aborted = pending.PendingRecoveryReferenceTests.aborted
    recover = pending.PendingRecoveryReferenceTests.recover
    assert_blocked = pending.PendingRecoveryReferenceTests.assert_blocked

    def crash(self, target, stage):
        child = multiprocessing.get_context("spawn").Process(
            target=target, args=(self.provider, self.authority, self.identity, stage))
        child.start()
        try:
            child.join(20)
            self.assertFalse(child.is_alive(), "child did not reach crash boundary")
            self.assertEqual(child.exitcode, EXIT)
        finally:
            if child.is_alive():
                child.kill()
                child.join(5)
            child.close()

    def prepare_committed(self):
        self.setup_receipts()
        with self.assertRaisesRegex(RuntimeError, "provider commit reply lost"):
            with self.guarded(lost=True).transaction() as tx:
                tx.halt()

    def assert_halted(self):
        with closing(sqlite3.connect(self.provider)) as db:
            self.assertEqual(db.execute("SELECT clock,halted FROM state").fetchall(),
                             [(1, 1)])

    def resolutions(self):
        with closing(sqlite3.connect(self.authority)) as db:
            return db.execute("SELECT outcome FROM resolutions").fetchall()

    def exercise_recovery_crash(self, outcome, stage):
        if outcome == "ABORTED":
            self.aborted()
        else:
            self.prepare_committed()
        before = self.journal().state()
        gate_before = self.transport().snapshot()
        provider_before = self.digest()
        self.crash(_recover_worker, stage)
        self.assert_halted()
        self.assertEqual(self.digest(), provider_before)
        if stage == "BEFORE_RECOVERY_COMMIT":
            self.assert_blocked(before)
            self.assertEqual(self.transport().snapshot(), gate_before)
            self.assertEqual(self.resolutions(), [])
            self.recover()
        else:
            self.assertEqual(self.journal().state()[0], "COMPLETE")
        _, attempt, ticket, rev, prior, successor = before
        final = prior if outcome == "ABORTED" else successor
        self.assertEqual(self.journal().state(),
                         ("COMPLETE", attempt, ticket, rev, prior, final))
        self.assertEqual(self.transport().snapshot()[0], (rev+1, final, None))
        self.assertEqual(self.resolutions(), [(outcome,)])
        # Retrying resolution must not create a second receipt or advance revision.
        gate_after = self.transport().snapshot()
        with self.assertRaisesRegex(ValueError, "RECOVERY_NOT_PENDING"):
            self.recover()
        self.assertEqual(self.transport().snapshot(), gate_after)
        self.assertEqual(self.resolutions(), [(outcome,)])
        with self.wrapper().transaction() as tx:
            self.assertEqual(tx.checkpoint_digest(), final)
        self.assert_halted()

    def test_abort_death_before_recovery_commit(self):
        self.exercise_recovery_crash("ABORTED", "BEFORE_RECOVERY_COMMIT")

    def test_commit_death_before_recovery_commit(self):
        self.exercise_recovery_crash("COMMITTED", "BEFORE_RECOVERY_COMMIT")

    def test_abort_death_after_recovery_commit(self):
        self.exercise_recovery_crash("ABORTED", "AFTER_RECOVERY_COMMIT")

    def test_commit_death_after_recovery_commit(self):
        self.exercise_recovery_crash("COMMITTED", "AFTER_RECOVERY_COMMIT")

    def exercise_missing_receipt(self, stage, phase):
        self.setup_receipts()
        with self.wrapper().transaction() as tx:
            tx.halt()
        original = self.digest()
        self.crash(_receipt_worker, stage)
        before = self.journal().state()
        self.assertEqual(before[0], phase)
        self.assertEqual(self.digest(), original)
        self.assert_halted()
        gate_before = self.transport().snapshot()
        with closing(sqlite3.connect(self.provider)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provider_receipts").fetchone(),
                             (0,))
        with self.assertRaisesRegex(ValueError, "RECOVERY_RECEIPT_MISMATCH"):
            self.recover()
        self.assert_blocked(before)
        self.assertEqual(self.transport().snapshot(), gate_before)
        self.assertEqual(self.resolutions(), [])

    def test_death_before_bound_abort_receipt_is_durable(self):
        self.exercise_missing_receipt("BOUND_NO_RECEIPT", "BOUND")

    def test_death_after_prepare_before_commit_receipt_is_durable(self):
        self.exercise_missing_receipt("PREPARED_NO_RECEIPT", "PREPARED")
