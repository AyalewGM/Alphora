"""Integration evidence for inert CAS ledger checkpointing, not runtime trust.

Both SQLite files are synthetic, share the same administrative domain and
cannot establish independent authenticated retention or financial settlement.
"""
from contextlib import contextmanager
from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import patch

from alphora.session_authority_checkpoint_admission import (
    CheckpointGuardedProviderStore,
)
from alphora.session_authority_provider_issuance import issue_provider_challenge
from alphora.session_authority_provider_plan import HistoricalOnly
from alphora.session_authority_provider_snapshot import provider_ledger_digest
from alphora.session_authority_provider_store import (
    CommittedOnly, commit_provider_cas,
)
import test_session_authority_provider_plan as fixtures
from test_session_authority_checkpoint_admission import Gate


class _SnapshotTransaction:
    """Delegate the actual fixture transaction; enumerate under its lock."""
    def __init__(self, tx, authority):
        self.tx, self.authority = tx, authority

    def __getattr__(self, name):
        return getattr(self.tx, name)

    def checkpoint_digest(self):
        tx = self.tx
        clock = tx.db.execute("SELECT singleton, observed FROM clock_floor").fetchall()
        if len(clock) != 1 or clock[0][0] != 1:
            raise ValueError("INVALID_FIXTURE_CLOCK_ROWS")
        return provider_ledger_digest(
            authority_id=self.authority, clock_floor=clock[0][1],
            enrollments=[tx.enrollment(scope) for scope, in
                         tx.db.execute("SELECT scope FROM enrollment")],
            challenges=[tx.challenge(scope, key) for scope, key in
                        tx.db.execute("SELECT scope,challenge FROM challenge")],
            operations=[(scope, op, key, tx.operation(scope, op))
                        for scope, op, key in tx.db.execute(
                            "SELECT scope,op,challenge FROM operation")])


class _SnapshotStore(fixtures._FixtureStore):
    def __init__(self, path, authority, **kwargs):
        super().__init__(path, **kwargs)
        self.authority = authority

    @contextmanager
    def transaction(self):
        with super().transaction() as tx:
            yield _SnapshotTransaction(tx, self.authority)


class ProviderCheckpointIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ProviderPersistenceTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture.f
        self.path = self.fixture.path
        self.authority = self.f.enrollment.authority_id
        self.principal = self.f.enrollment.principal_digest
        self.gate_path = self.path + ".checkpoint"
        self.initial = self.digest()
        self.gate = Gate(self.gate_path, self.authority, initial=self.initial)

    def store(self, **kwargs):
        return _SnapshotStore(self.path, self.authority, **kwargs)

    def digest(self):
        with self.store().transaction() as tx:
            return tx.checkpoint_digest()

    def guarded(self, **kwargs):
        return CheckpointGuardedProviderStore(
            self.store(**kwargs), Gate(self.gate_path, self.authority),
            authority_id=self.authority)

    def issue(self, **kwargs):
        with patch("alphora.session_authority_provider_issuance.secrets.token_hex",
                   return_value="4" * 64):
            return issue_provider_challenge(
                self.guarded(**kwargs), authority_id=self.authority,
                enrollment_digest=self.f.enrollment.enrollment_digest,
                authenticated_principal_digest=self.principal,
                proposal=self.f.request.proposal)

    def commit(self, request=None, **kwargs):
        return commit_provider_cas(
            self.guarded(**kwargs), self.f.request if request is None else request,
            authenticated_principal_digest=self.principal)

    def backup(self):
        path = self.path + ".backup"
        with sqlite3.connect(self.path) as src, sqlite3.connect(path) as dst:
            src.backup(dst)
        return path

    def restore(self, path):
        with sqlite3.connect(path) as src, sqlite3.connect(self.path) as dst:
            src.backup(dst)

    def test_issue_commit_and_historical_retry_bind_actual_ledger(self):
        challenge = self.issue()
        issued_digest = self.digest()
        self.assertNotEqual(issued_digest, self.initial)
        self.assertEqual(self.gate.state(), (1, issued_digest, None))
        request = replace(self.f.request, challenge=challenge.challenge)
        committed = self.commit(request)
        self.assertIs(type(committed), CommittedOnly)
        committed_digest = self.digest()
        self.assertNotEqual(committed_digest, issued_digest)
        self.assertEqual(self.gate.state(), (2, committed_digest, None))
        self.assertEqual(self.commit(request), HistoricalOnly(committed.record))
        self.assertEqual(self.gate.state(), (3, committed_digest, None))
        self.assertEqual(len(self.fixture.snapshot()[2]), 1)

    def test_complete_precommit_backup_rejected_before_retry_or_issue(self):
        backup = self.backup()
        committed = self.commit()
        self.assertIs(type(committed), CommittedOnly)
        retained = self.gate.state()
        self.assertEqual(retained, (1, self.digest(), None))
        self.restore(backup)
        self.assertEqual(self.digest(), self.initial)
        before = self.fixture.snapshot()
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            self.commit()
        pending = self.gate.state()
        self.assertEqual(pending[:2], retained[:2])
        self.assertIsNotNone(pending[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            self.issue()
        self.assertEqual(self.fixture.snapshot(), before)
        self.assertEqual(self.gate.state(), pending)

    def test_clock_only_expiry_commit_is_bound_and_old_clock_rejected(self):
        backup = self.backup()
        before = self.fixture.snapshot()
        with self.assertRaises(ValueError):
            self.commit(now=100)
        retained = self.gate.state()
        self.assertEqual(retained, (1, self.digest(), None))
        self.assertNotEqual(retained[1], self.initial)
        self.assertEqual(self.fixture.snapshot(), before)
        self.restore(backup)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            self.issue(now=100)
        self.assertEqual(self.gate.state()[:2], retained[:2])
        self.assertIsNotNone(self.gate.state()[2])
        self.assertEqual(self.fixture.snapshot(), before)

    def test_lost_cas_commit_reply_keeps_prior_checkpoint_pending(self):
        with self.assertRaisesRegex(RuntimeError, "lost reply"):
            self.commit(fault="lost_reply")
        self.assertEqual(len(self.fixture.snapshot()[2]), 1)
        self.assertNotEqual(self.digest(), self.initial)
        pending = self.gate.state()
        self.assertEqual(pending[:2], (0, self.initial))
        self.assertIsNotNone(pending[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            self.commit()
        self.assertEqual(self.gate.state(), pending)
