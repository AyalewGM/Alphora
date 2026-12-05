"""Scoped canonical ledger tests; no independent provider or runtime gate."""
from dataclasses import replace
import sqlite3
import unittest

from alphora.session_authority_provider_snapshot import provider_ledger_digest
import test_session_authority_provider_plan as fixtures


class ProviderSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ProviderPersistenceTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture.f

    def fingerprint(self, **overrides):
        # Enumerate every row from the actual CAS fixture under its write lock.
        with fixtures._FixtureStore(self.fixture.path).transaction() as tx:
            enrollments = [tx.enrollment(scope) for scope, in
                           tx.db.execute("SELECT scope FROM enrollment")]
            challenges = [tx.challenge(scope, key) for scope, key in
                          tx.db.execute("SELECT scope,challenge FROM challenge")]
            operations = [(scope, op, key, tx.operation(scope, op))
                          for scope, op, key in tx.db.execute(
                              "SELECT scope,op,challenge FROM operation")]
            fields = dict(authority_id=self.f.enrollment.authority_id,
                          clock_floor=tx.clock_floor(), enrollments=enrollments,
                          challenges=challenges, operations=operations)
            fields.update(overrides)
            return provider_ledger_digest(**fields)

    def test_committed_and_clock_state_have_distinct_digests(self):
        before = self.fingerprint()
        self.fixture.commit()
        committed = self.fingerprint()
        self.assertNotEqual(before, committed)
        self.assertEqual(committed, self.fingerprint())
        self.fixture.commit(now=200)
        self.assertNotEqual(committed, self.fingerprint())
        with sqlite3.connect(self.fixture.path) as db:
            db.execute("UPDATE clock_floor SET observed=99")
        self.assertEqual(committed, self.fingerprint())

    def test_challenge_order_is_canonical_and_quarantine_is_bound(self):
        c = self.f.challenge
        other = replace(c, challenge="2" * 64)
        self.fixture.add_challenge(other)
        a = self.fingerprint(challenges=[c, other])
        self.assertEqual(a, self.fingerprint(challenges=[other, c]))
        self.assertNotEqual(a, self.fingerprint(challenges=[c]))
        with sqlite3.connect(self.fixture.path) as db:
            db.execute("UPDATE enrollment SET quarantine=1")
        self.assertNotEqual(a, self.fingerprint())

    def test_missing_or_corrupt_committed_history_rejects(self):
        self.fixture.commit()
        self.assertIsInstance(self.fingerprint(), str)
        for overrides in (dict(operations=[]), dict(challenges=[]),
                          dict(enrollments=[]), dict(clock_floor=None)):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.fingerprint(**overrides)
        with sqlite3.connect(self.fixture.path) as db:
            db.execute("UPDATE operation SET receipt=?", (b"corrupt",))
        with self.assertRaises(ValueError):
            self.fingerprint()

    def test_duplicate_and_foreign_records_reject(self):
        e, c = self.f.enrollment, self.f.challenge
        for overrides in (dict(enrollments=[e, e]), dict(challenges=[c, c]),
                          dict(authority_id="0" * 64),
                          dict(challenges=[replace(c, principal_digest="0" * 64)]),
                          dict(clock_floor=True)):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.fingerprint(**overrides)
