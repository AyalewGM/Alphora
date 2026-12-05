"""Inert combined CAS/equity checkpoint regression, NOT operational settlement.

Both ledgers share one synthetic SQLite transaction; the separate gate file
is still in the same administrative domain. No runtime writers are fenced.
"""
from contextlib import contextmanager
from decimal import Decimal as D
import hashlib
import sqlite3
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointGuardedProviderStore
from alphora.session_authority_contract import _canonical
from alphora.session_authority_provider_store import CommittedOnly, commit_provider_cas
from alphora.paper_config import PaperRiskConfig
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import equity_history_digest
from test_session_authority_checkpoint_admission import Gate
from test_session_authority_provider_checkpoint_integration import _SnapshotTransaction
import test_session_authority_provider_plan as fixtures


class _CombinedTransaction(_SnapshotTransaction):
    def checkpoint_digest(self):
        db = self.tx.db
        if not db.in_transaction:
            raise ValueError("COMBINED_TRANSACTION_REQUIRED")
        scopes = db.execute("SELECT scope FROM enrollment").fetchall()
        if len(scopes) != 1:
            raise ValueError("COMBINED_SINGLE_ENROLLMENT_REQUIRED")
        e = self.tx.enrollment(scopes[0][0])
        provider = super().checkpoint_digest()
        financial = equity_history_digest(
            db, authority_id=e.authority_id, account_digest=e.account_digest,
            generation=e.generation)
        return hashlib.sha256(_canonical([
            "alphora.synthetic-combined-cas-equity.v1", e.authority_id,
            e.enrollment_digest, e.account_digest, e.generation,
            provider, financial,
        ])).hexdigest()


class _CombinedStore(fixtures._FixtureStore):
    def __init__(self, path, authority, **kwargs):
        super().__init__(path, **kwargs)
        self.authority = authority

    @contextmanager
    def transaction(self):
        with super().transaction() as tx:
            yield _CombinedTransaction(tx, self.authority)


class CombinedEquityAuthorityTests(unittest.TestCase):
    def initialize(self, amount="100000"):
        self.fixture = fixtures.ProviderPersistenceTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        self.f = self.fixture.f
        self.authority = self.f.enrollment.authority_id
        self.gate_path = self.path + ".combined"
        with self.store().transaction() as tx:
            SessionEquityCheckpoint(tx.db).bootstrap(
                "2026-11-02", D(amount), "a"*64, proven_new_book=True,
                policy=PaperRiskConfig(D(amount)))
        self.initial = self.digest()
        self.gate = Gate(self.gate_path, self.authority, initial=self.initial)

    def store(self, **kwargs):
        return _CombinedStore(self.path, self.authority, **kwargs)

    def guarded(self, **kwargs):
        return CheckpointGuardedProviderStore(
            self.store(**kwargs), Gate(self.gate_path, self.authority),
            authority_id=self.authority)

    def digest(self):
        with self.store().transaction() as tx:
            return tx.checkpoint_digest()

    def mark(self, tx, amount, receipt):
        book = SessionEquityCheckpoint(tx.db)
        old = book.snapshot()
        return book.observe(session_id=old.session_id, equity=D(amount),
                            receipt=receipt*64, expected_revision=old.revision,
                            reconciled=True, marks_verified=True)

    def rollover(self, amount):
        with self.guarded().transaction() as tx:
            old = self.mark(tx, amount, "b")
            SessionEquityCheckpoint(tx.db).rollover(
                previous_session=old.session_id, next_session="2026-11-03",
                opening_equity=D(amount), opening_receipt="c"*64,
                expected_revision=old.revision, reconciled=True,
                zero_pending=True, verified_calendar=True)

    def backup(self):
        path = self.path + ".before"
        with sqlite3.connect(self.path) as src, sqlite3.connect(path) as dst:
            src.backup(dst)
        return path

    def restore(self, path):
        with sqlite3.connect(path) as src, sqlite3.connect(self.path) as dst:
            src.backup(dst)

    def test_financial_only_rollback_rejected_even_with_unchanged_cas(self):
        self.initialize()
        self.rollover("105000")
        with self.guarded().transaction() as tx:
            self.assertFalse(self.mark(tx, "102900.01", "d").halted)
        backup = self.backup()
        before_cas = self.fixture.snapshot()
        with self.guarded().transaction() as tx:
            self.assertTrue(self.mark(tx, "102900", "e").halted)
        with self.guarded().transaction() as tx:
            self.assertTrue(self.mark(tx, "102000", "f").halted)
        with self.guarded().transaction() as tx:
            self.assertTrue(self.mark(tx, "105000", "1").halted)
        retained = self.gate.state()
        self.assertEqual(retained[1], self.digest())
        self.assertEqual(before_cas, self.fixture.snapshot())
        self.restore(backup)
        self.assertEqual(before_cas, self.fixture.snapshot())
        with self.store().transaction() as tx:
            self.assertFalse(SessionEquityCheckpoint(tx.db).snapshot().halted)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.guarded().transaction():
                self.fail("pre-halt financial state entered admission")
        self.assertEqual(self.gate.state()[:2], retained[:2])
        self.assertIsNotNone(self.gate.state()[2])

    def test_exact_lower_opening_boundary_and_cas_receipt_share_checkpoint(self):
        self.initialize("96000")
        self.rollover("95000")
        with self.guarded().transaction() as tx:
            self.assertFalse(self.mark(tx, "93100.01", "d").halted)
        with self.guarded().transaction() as tx:
            self.assertTrue(self.mark(tx, "93100", "e").halted)
        halted_digest = self.digest()
        # Inert CLAIM/DRAIN provider CAS, not permission to dispatch a BUY.
        committed = commit_provider_cas(
            self.guarded(), self.f.request,
            authenticated_principal_digest=self.f.enrollment.principal_digest)
        self.assertIs(type(committed), CommittedOnly)
        self.assertNotEqual(halted_digest, self.digest())
        self.assertEqual(self.gate.state(), (4, self.digest(), None))
        with self.store().transaction() as tx:
            self.assertTrue(SessionEquityCheckpoint(tx.db).snapshot().halted)
        self.assertEqual(len(self.fixture.snapshot()[2]), 1)

    def test_combined_failure_rolls_back_both_domains_and_retains_ticket(self):
        self.initialize()
        with self.assertRaisesRegex(RuntimeError, "combined failure"):
            with self.guarded().transaction() as tx:
                SessionEquityCheckpoint(tx.db).halt()
                self.assertEqual(tx.advance_clock_floor(0, 99), 1)
                self.assertNotEqual(tx.checkpoint_digest(), self.initial)
                raise RuntimeError("combined failure")
        self.assertEqual(self.digest(), self.initial)
        self.assertEqual(self.gate.state()[:2], (0, self.initial))
        self.assertIsNotNone(self.gate.state()[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.guarded().transaction():
                self.fail("uncertain operation admitted")

    def test_lost_combined_commit_reply_preserves_halt_and_blocks_admission(self):
        self.initialize()
        with self.assertRaisesRegex(RuntimeError, "lost reply"):
            with self.guarded(fault="lost_reply").transaction() as tx:
                SessionEquityCheckpoint(tx.db).halt()
                self.assertEqual(tx.advance_clock_floor(0, 99), 1)
        with self.store().transaction() as tx:
            self.assertTrue(SessionEquityCheckpoint(tx.db).snapshot().halted)
            self.assertEqual(tx.clock_floor(), 99)
        self.assertNotEqual(self.digest(), self.initial)
        self.assertEqual(self.gate.state()[:2], (0, self.initial))
        self.assertIsNotNone(self.gate.state()[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.guarded().transaction():
                self.fail("uncertain halt admitted")
