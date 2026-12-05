"""Real child-process death at synthetic checkpoint transaction boundaries.

These tests deliberately terminate the worker with os._exit, without running
Python cleanup or transaction context-manager exits. Three local SQLite files
and a synthetic proof oracle are not independently administered retention.
"""
from contextlib import closing, contextmanager
import multiprocessing
import os
from pathlib import Path
import sqlite3
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_checkpoint_attempt import (
    CorrelatedCheckpointGate, CorrelatedIntentGuardedStore,
)
from alphora.session_checkpoint_recovery import RecoveryFinding
from test_session_authority_checkpoint_admission import Store
from test_session_checkpoint_durable_attempt import DurableTransport
from test_session_checkpoint_intent import Journal, CheckpointIntentTests
from test_session_checkpoint_proof_gate import FixtureProofs


_EXIT = 77


def _die_at(boundary, stage):
    if boundary == stage:
        os._exit(_EXIT)


def _worker(provider, authority, journal_path, identity, boundary):
    oracle = FixtureProofs()

    class CrashJournal(Journal):
        def start(self, *args):
            result = super().start(*args)
            if result is True:
                _die_at(boundary, "STARTED")
            return result

        def bind(self, *args):
            result = super().bind(*args)
            if result is True:
                _die_at(boundary, "BOUND")
            return result

        def prepare(self, *args):
            result = super().prepare(*args)
            if result is True:
                _die_at(boundary, "PREPARED")
            return result

        def complete(self, *args):
            result = super().complete(*args)
            if result is True:
                _die_at(boundary, "COMPLETE")
            return result

    class CrashTransport(DurableTransport):
        def begin_attempt(self, *args):
            reply = super().begin_attempt(*args)
            _die_at(boundary, "BEGIN")
            return reply

        def confirm_attempt(self, *args):
            reply = super().confirm_attempt(*args)
            _die_at(boundary, "CONFIRM")
            return reply

    class CrashStore(Store):
        @contextmanager
        def transaction(self):
            with super().transaction() as tx:
                yield tx
            _die_at(boundary, "PROVIDER_COMMIT")

    gate = CorrelatedCheckpointGate(
        CrashTransport(authority, identity, oracle),
        pinned_identity=identity, verify_proof=oracle.verify)
    wrapper = CorrelatedIntentGuardedStore(
        CrashStore(provider), gate, CrashJournal(journal_path, identity),
        pinned_identity=identity)
    with wrapper.transaction() as tx:
        tx.halt()
    # If the requested crash hook was never executed, exit normally (test fails).


class CheckpointProcessDeathTests(unittest.TestCase):
    setUp = CheckpointIntentTests.setUp
    journal = CheckpointIntentTests.journal
    digest = CheckpointIntentTests.digest

    def _exercise(self, boundary, phase, *, claimed, committed, confirmed):
        authority = Path(self.gate_path).with_name("crash-authority.sqlite")
        oracle = FixtureProofs()
        transport = DurableTransport(authority, self.identity, oracle)
        transport.enroll(self.initial)
        worker = multiprocessing.get_context("spawn").Process(
            target=_worker,
            args=(self.provider, authority, self.journal_path,
                  self.identity, boundary))
        worker.start()
        try:
            worker.join(20)
            self.assertFalse(worker.is_alive(), "child did not reach crash hook")
            self.assertEqual(worker.exitcode, _EXIT, "wrong exit path")
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(5)
            worker.close()

        # The parent opens fresh connections, without re-enrolling any file.
        state = self.journal().state()
        actual_phase, attempt, ticket, rev, prior, successor = state
        self.assertEqual(actual_phase, phase)
        self.assertIsNotNone(attempt)
        with closing(sqlite3.connect(self.provider)) as db:
            self.assertEqual(db.execute("SELECT clock,halted FROM state").fetchall(),
                             [(1, 1)] if committed else [(0, 0)])
        observed = self.digest()
        if committed:
            self.assertNotEqual(observed, self.initial)
        else:
            self.assertEqual(observed, self.initial)

        snapshot = transport.snapshot()
        expected_gate = (1, observed, None) if confirmed else (
            0, self.initial, attempt if claimed else None)
        self.assertEqual(snapshot[0], expected_gate)
        self.assertEqual(snapshot[1], [
            (attempt, attempt, 0, self.initial, observed if confirmed else None)
        ] if claimed else [])
        if phase == "STARTED":
            self.assertEqual((ticket, rev, prior, successor), (None,) * 4)
        else:
            self.assertEqual((ticket, rev, prior), (attempt, 0, self.initial))
        if phase in ("PREPARED", "COMPLETE"):
            self.assertIsNotNone(successor)
            self.assertNotEqual(successor, self.initial)
            if committed:
                self.assertEqual(successor, observed)
        else:
            self.assertIsNone(successor)

        gate = CorrelatedCheckpointGate(transport, pinned_identity=self.identity,
                                        verify_proof=oracle.verify)
        if claimed and not confirmed:
            pending = gate.inspect_pending_attempt(self.identity, attempt)
            self.assertEqual(pending, CheckpointTicket(attempt, 0, self.initial))
        if confirmed:
            self.assertIs(gate.inspect_confirmed_attempt(
                self.identity, attempt, original_claim=CheckpointTicket(ticket, rev, prior),
                intended_successor=successor, provider_digest=observed),
                RecoveryFinding.CONFIRMED_MATCH)
        self.assertEqual(transport.snapshot(), snapshot)
        self.assertEqual(self.journal().state(), state)

        wrapper = CorrelatedIntentGuardedStore(
            Store(self.provider), gate, self.journal(), pinned_identity=self.identity)
        if phase != "COMPLETE":
            with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
                with wrapper.transaction():
                    self.fail("unresolved attempt admitted")
            self.assertEqual(self.journal().state(), state)
            self.assertEqual(transport.snapshot(), snapshot)
            self.assertEqual(self.digest(), observed)
        else:
            # A completed halt is retained, even after cold no-op verification.
            # This synthetic transaction is not permission to trade or clear halt.
            with wrapper.transaction() as tx:
                self.assertEqual(tx.checkpoint_digest(), observed)
            self.assertEqual(transport.snapshot()[0], (2, observed, None))
            self.assertEqual(self.digest(), observed)

    def test_death_after_started_before_begin(self):
        self._exercise("STARTED", "STARTED", claimed=False,
                       committed=False, confirmed=False)

    def test_death_after_begin_before_bind(self):
        self._exercise("BEGIN", "STARTED", claimed=True,
                       committed=False, confirmed=False)

    def test_death_after_bound_before_provider_entry(self):
        self._exercise("BOUND", "BOUND", claimed=True,
                       committed=False, confirmed=False)

    def test_death_after_prepared_before_provider_commit(self):
        self._exercise("PREPARED", "PREPARED", claimed=True,
                       committed=False, confirmed=False)

    def test_death_after_provider_commit_before_confirmation(self):
        self._exercise("PROVIDER_COMMIT", "PREPARED", claimed=True,
                       committed=True, confirmed=False)

    def test_death_after_confirmation_before_complete(self):
        self._exercise("CONFIRM", "PREPARED", claimed=True,
                       committed=True, confirmed=True)

    def test_death_after_complete_preserves_halt(self):
        self._exercise("COMPLETE", "COMPLETE", claimed=True,
                       committed=True, confirmed=True)
