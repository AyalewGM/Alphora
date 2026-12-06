"""Inert provider CAS planner tests, not authenticated service execution."""
from dataclasses import replace
import hashlib
import unittest

from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, _canonical,
)
from alphora.session_authority_exchange import AuthorityExchangeRequest
from alphora.session_authority_provider_plan import (
    HistoricalOnly, NewTransitionPlan, ProviderChallenge, ProviderEnrollment,
    RestoreCheckpoint, plan_cas, require_restore_checkpoint_match,
)
from alphora.session_authority import PendingIntent
from alphora.session_writer_fence import JournalAnchor


class ProviderPlanTest(unittest.TestCase):
    def setUp(self):
        session = "2026-11-30"
        genesis_receipt = "a" * 64
        history = hashlib.sha256(_canonical([
            "alphora.session-writer-events.v1",
            [[1, session, "GENESIS", None, genesis_receipt]],
        ])).hexdigest()
        genesis = JournalAnchor(session, genesis_receipt, 1, history)
        self.initial = AuthorityStateCandidate("b" * 64, 7, 1, genesis)
        self.drained = replace(self.initial, sequence=2, draining=True)
        self.request = AuthorityExchangeRequest(
            "c" * 64, "d" * 64, "e" * 64, "f" * 64,
            AuthorityCASProposal(self.initial, self.drained, "1" * 64, "DRAIN"),
        )
        self.enrollment = ProviderEnrollment(
            "c" * 64, "d" * 64, "e" * 64, "b" * 64, 7, self.initial, False)
        self.challenge = ProviderChallenge(
            "f" * 64, "d" * 64, "e" * 64, 7,
            self.request.proposal.comparison_digest(), 100, False)

    def plan(self, **changes):
        kwargs = dict(request=self.request, enrollment=self.enrollment,
                      authenticated_principal_digest="e" * 64,
                      challenge=self.challenge, prior_operation=None,
                      provider_now=99)
        kwargs.update(changes)
        return plan_cas(**kwargs)

    def test_new_transition_and_exact_historical_retry(self):
        plan = self.plan()
        self.assertIs(type(plan), NewTransitionPlan)
        self.assertEqual(plan.successor, self.drained)
        self.assertEqual(plan.consume_challenge, self.challenge.challenge)
        self.assertEqual(plan.operation_id, self.request.proposal.operation_id)
        self.assertEqual(self.enrollment.current, self.initial)
        retained = replace(self.enrollment, current=self.drained)
        used = replace(self.challenge, consumed=True)
        retry = self.plan(enrollment=retained, challenge=used,
                          prior_operation=plan.record, provider_now=200)
        self.assertEqual(retry, HistoricalOnly(plan.record))
        for changes in (
            dict(enrollment=self.enrollment, challenge=used,
                 prior_operation=plan.record),  # restored predecessor
            dict(enrollment=retained, challenge=used),
            dict(enrollment=retained, prior_operation=plan.record),
            dict(enrollment=replace(retained, restore_quarantined=True),
                 challenge=used, prior_operation=plan.record),
            dict(enrollment=retained, challenge=used,
                 prior_operation=replace(plan.record, receipt_bytes=b"bad")),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.plan(**changes)

    def test_provider_scope_and_expiry_fail_closed(self):
        for changes in (
            dict(authenticated_principal_digest="0" * 64),
            dict(enrollment=None),
            dict(enrollment=replace(self.enrollment, generation=2**63)),
            dict(enrollment=replace(self.enrollment, restore_quarantined=True)),
            dict(enrollment=replace(self.enrollment, current=self.drained)),
            dict(challenge=None),
            dict(challenge=replace(self.challenge, proposal_digest="0" * 64)),
            dict(challenge=replace(self.challenge, principal_digest="0" * 64)),
            dict(challenge=replace(self.challenge, generation=True)),
            dict(challenge=replace(self.challenge, consumed=True)),
            dict(challenge=replace(self.challenge, expires_at=True)),
            dict(provider_now=100), dict(provider_now=True),
            dict(request=replace(self.request, challenge="0" * 64)),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.plan(**changes)

    def test_historical_receipt_requires_reachable_current_state(self):
        genesis = self.initial.genesis
        work, receipt = "2" * 64, "3" * 64
        history = hashlib.sha256(_canonical([
            "alphora.session-writer-events.v1",
            [[1, genesis.session_id, "GENESIS", None, genesis.genesis_receipt],
             [2, genesis.session_id, "CLAIM", work, receipt]],
        ])).hexdigest()
        intent = PendingIntent(genesis, replace(genesis, revision=2,
                                               history_digest=history),
                               "CLAIM", work, receipt)
        claimed = replace(self.initial, sequence=2, pending=intent)
        claim_drained = replace(claimed, sequence=3, draining=True)
        for state in (self.drained, claimed, claim_drained):
            state.validate_history()
        direct = self.plan()
        used = replace(self.challenge, consumed=True)
        with self.assertRaisesRegex(ValueError, "HISTORY_MISMATCH"):
            self.plan(enrollment=replace(self.enrollment, current=claim_drained),
                      challenge=used, prior_operation=direct.record)
        self.assertEqual(self.plan(
            enrollment=replace(self.enrollment, current=self.drained),
            challenge=used, prior_operation=direct.record),
            HistoricalOnly(direct.record))

        claim_request = replace(self.request, challenge="4" * 64,
            proposal=AuthorityCASProposal(self.initial, claimed, work, "CLAIM"))
        claim_challenge = replace(self.challenge, challenge="4" * 64,
            proposal_digest=claim_request.proposal.comparison_digest())
        claim = self.plan(request=claim_request, challenge=claim_challenge)
        for state in (claimed, claim_drained):
            self.assertEqual(self.plan(request=claim_request,
                challenge=replace(claim_challenge, consumed=True),
                enrollment=replace(self.enrollment, current=state),
                prior_operation=claim.record), HistoricalOnly(claim.record))
        with self.assertRaisesRegex(ValueError, "HISTORY_MISMATCH"):
            self.plan(request=claim_request,
                challenge=replace(claim_challenge, consumed=True),
                enrollment=replace(self.enrollment, current=self.drained),
                prior_operation=claim.record)

        drain_request = replace(self.request, challenge="5" * 64,
            proposal=AuthorityCASProposal(claimed, claim_drained, "6" * 64,
                                          "DRAIN"))
        drain_challenge = replace(self.challenge, challenge="5" * 64,
            proposal_digest=drain_request.proposal.comparison_digest())
        drain = self.plan(request=drain_request, challenge=drain_challenge,
                          enrollment=replace(self.enrollment, current=claimed))
        self.assertEqual(self.plan(request=drain_request,
            challenge=replace(drain_challenge, consumed=True),
            enrollment=replace(self.enrollment, current=claim_drained),
            prior_operation=drain.record), HistoricalOnly(drain.record))


    def test_restore_checkpoint_is_exact_and_non_authorizing(self):
        e = replace(self.enrollment, current=self.drained,
                    restore_quarantined=True)
        checkpoint = RestoreCheckpoint(
            e.authority_id, e.enrollment_digest, e.principal_digest,
            e.account_digest, e.generation, e.current)
        self.assertIsNone(require_restore_checkpoint_match(e, checkpoint))
        self.assertTrue(e.restore_quarantined)
        with self.assertRaises(ValueError):
            self.plan(enrollment=e)
        genesis = self.initial.genesis
        receipt = "7" * 64
        history = hashlib.sha256(_canonical([
            "alphora.session-writer-events.v1",
            [[1, genesis.session_id, "GENESIS", None, receipt]],
        ])).hexdigest()
        divergent = replace(self.drained, genesis=replace(
            genesis, genesis_receipt=receipt, history_digest=history))
        divergent.validate_history()
        for retained in (None, replace(checkpoint, current=self.initial),
                         replace(checkpoint, current=divergent),
                         replace(checkpoint, authority_id="0" * 64),
                         replace(checkpoint, enrollment_digest="0" * 64),
                         replace(checkpoint, principal_digest="0" * 64),
                         replace(checkpoint, account_digest="0" * 64),
                         replace(checkpoint, generation=True),
                         replace(checkpoint, generation=8,
                                 current=replace(self.drained, generation=8))):
            with self.subTest(retained=retained), self.assertRaises(ValueError):
                require_restore_checkpoint_match(e, retained)
        with self.assertRaises(ValueError):
            require_restore_checkpoint_match(self.enrollment, checkpoint)


# Concrete SQLite fixture ONLY. Separate connection per transaction, including
# concurrent writers; no authentication or independent restore domain.
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from alphora.session_authority_contract import _wire_state
from alphora.session_authority_provider_plan import HistoricalOperation
from alphora.session_authority_provider_store import (
    CommittedOnly, commit_provider_cas,
)


class _FixtureStore:
    def __init__(self, path, *, fault=None, now=99):
        self.path, self.fault, self.clock = path, fault, now

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield _FixtureTransaction(db, self)
            db.commit()
            if self.fault == "crash_after_commit":
                os._exit(73)
            if self.fault == "lost_reply":
                raise RuntimeError("lost reply after commit")
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


class _FixtureTransaction:
    def __init__(self, db, store):
        self.db, self.store = db, store

    def enrollment(self, scope):
        row = self.db.execute(
            "SELECT authority, scope, principal, account, generation, state, "
            "quarantine FROM enrollment WHERE scope=?", (scope,)).fetchone()
        if row is None:
            return None
        state = _wire_state(json.loads(row[5]))
        if state.canonical_bytes() != row[5] or row[6] not in (0, 1):
            raise ValueError("corrupt fixture state")
        return ProviderEnrollment(*row[:5], state, bool(row[6]))

    def challenge(self, scope, key):
        row = self.db.execute(
            "SELECT challenge, scope, principal, generation, proposal, expiry, "
            "consumed FROM challenge WHERE scope=? AND challenge=?",
            (scope, key)).fetchone()
        if row is None:
            return None
        if row[6] not in (0, 1):
            raise ValueError("corrupt fixture challenge")
        return ProviderChallenge(*row[:6], bool(row[6]))

    def operation(self, scope, key):
        row = self.db.execute(
            "SELECT request, receipt FROM operation WHERE scope=? AND op=?",
            (scope, key)).fetchone()
        return None if row is None else HistoricalOperation(*row)

    def now(self):
        return self.store.clock

    def clock_floor(self):
        row = self.db.execute(
            "SELECT observed FROM clock_floor WHERE singleton=1").fetchone()
        return None if row is None else row[0]

    def advance_clock_floor(self, expected, observed):
        return self._effect("clock",
            "UPDATE clock_floor SET observed=? WHERE singleton=1 AND observed=?",
            (observed, expected))

    def _effect(self, name, sql, args):
        n = self.db.execute(sql, args).rowcount
        if self.store.fault == "crash_" + name:
            os._exit(73)
        if self.store.fault == name:
            raise RuntimeError(name)
        if self.store.fault == "zero_" + name:
            return 0
        return n

    def challenge_counts(self, scope, observed):
        if self.store.fault == "invalid_counts":
            return (2, 1, 1)
        return self.db.execute(
            "SELECT COUNT(CASE WHEN scope=? AND consumed=0 AND expiry>? "
            "THEN 1 END), COUNT(CASE WHEN scope=? THEN 1 END), COUNT(*) "
            "FROM challenge", (scope, observed, scope)).fetchone()

    def retained_history_digest(self, *, exclude_challenge=None):
        from hashlib import sha256
        # Fixture-specific canonical representation of ordered SQLite scalar
        # tuples, including full request/receipt bytes and all row fields.
        challenges = tuple(row for row in self.db.execute(
            "SELECT * FROM challenge ORDER BY scope,challenge")
            if (row[1], row[0]) != exclude_challenge)
        operations = tuple(self.db.execute(
            "SELECT * FROM operation ORDER BY scope,op"))
        return sha256(repr((challenges, operations)).encode("utf-8")).hexdigest()

    def insert_challenge(self, c):
        return self._effect("issue",
            "INSERT INTO challenge VALUES (?,?,?,?,?,?,0)",
            (c.challenge, c.enrollment_digest, c.principal_digest,
             c.generation, c.proposal_digest, c.expires_at))

    def replace_state(self, scope, expected, successor):
        return self._effect("state",
            "UPDATE enrollment SET state=? WHERE scope=? AND state=? "
            "AND quarantine=0", (successor.canonical_bytes(), scope,
                                 expected.canonical_bytes()))

    def consume_challenge(self, scope, key):
        return self._effect("challenge",
            "UPDATE challenge SET consumed=1 WHERE scope=? AND challenge=? "
            "AND consumed=0", (scope, key))

    def insert_operation(self, scope, operation, challenge, record):
        return self._effect("operation",
            "INSERT INTO operation VALUES (?,?,?,?,?)",
            (scope, operation, challenge, record.request_bytes,
             record.receipt_bytes))


class ProviderPersistenceTest(unittest.TestCase):
    def setUp(self):
        fixture = ProviderPlanTest()
        fixture.setUp()
        self.f = fixture
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "authority-fixture.sqlite")
        self.scope = fixture.enrollment.enrollment_digest
        e = fixture.enrollment
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE enrollment (
                    authority TEXT NOT NULL, scope TEXT PRIMARY KEY NOT NULL,
                    principal TEXT NOT NULL, account TEXT NOT NULL,
                    generation INTEGER NOT NULL, state BLOB NOT NULL,
                    quarantine INTEGER NOT NULL CHECK(quarantine IN (0,1)));
                CREATE TABLE clock_floor (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    observed INTEGER NOT NULL);
                INSERT INTO clock_floor VALUES (1, 0);
                CREATE TABLE challenge (
                    challenge TEXT NOT NULL, scope TEXT NOT NULL,
                    principal TEXT NOT NULL, generation INTEGER NOT NULL,
                    proposal TEXT NOT NULL, expiry INTEGER NOT NULL,
                    consumed INTEGER NOT NULL CHECK(consumed IN (0,1)),
                    PRIMARY KEY(scope,challenge));
                CREATE TABLE operation (
                    scope TEXT NOT NULL, op TEXT NOT NULL,
                    challenge TEXT NOT NULL, request BLOB NOT NULL,
                    receipt BLOB NOT NULL, PRIMARY KEY(scope,op),
                    UNIQUE(scope,challenge));
            """)
            db.execute("INSERT INTO enrollment VALUES (?,?,?,?,?,?,0)",
                       (e.authority_id, self.scope, e.principal_digest,
                        e.account_digest, e.generation, e.current.canonical_bytes()))
        self.add_challenge(fixture.challenge)

    def add_challenge(self, c):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO challenge VALUES (?,?,?,?,?,?,0)",
                       (c.challenge, c.enrollment_digest, c.principal_digest,
                        c.generation, c.proposal_digest, c.expires_at))

    def commit(self, request=None, *, fault=None, now=99, principal=None):
        return commit_provider_cas(_FixtureStore(self.path, fault=fault, now=now),
            self.f.request if request is None else request,
            authenticated_principal_digest=(self.f.enrollment.principal_digest
                                             if principal is None else principal))

    def snapshot(self):
        with sqlite3.connect(self.path) as db:
            return tuple(tuple(db.execute(sql)) for sql in (
                "SELECT * FROM enrollment ORDER BY scope",
                "SELECT * FROM challenge ORDER BY scope,challenge",
                "SELECT * FROM operation ORDER BY scope,op"))

    def test_every_write_rolls_back_and_exact_retry_after_lost_reply(self):
        before = self.snapshot()
        for fault in ("state", "challenge", "operation", "zero_state",
                      "zero_challenge", "zero_operation"):
            with self.subTest(fault=fault):
                with self.assertRaises((RuntimeError, ValueError)):
                    self.commit(fault=fault)
                self.assertEqual(self.snapshot(), before)
        with self.assertRaisesRegex(RuntimeError, "lost reply"):
            self.commit(fault="lost_reply")
        after = self.snapshot()
        self.assertEqual(after[0][0][5], self.f.drained.canonical_bytes())
        self.assertEqual(after[1][0][-1], 1)
        self.assertEqual(len(after[2]), 1)
        expected = self.f.plan().record
        self.assertEqual(self.commit(now=200), HistoricalOnly(expected))
        self.assertEqual(self.snapshot(), after)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE enrollment SET quarantine=1 WHERE scope=?",
                       (self.scope,))
        quarantined = self.snapshot()
        with self.assertRaises(ValueError):
            self.commit(now=200)
        self.assertEqual(self.snapshot(), quarantined)

    def test_cas_rejects_false_success_with_cross_write_corruption(self):
        # SQLite reports a successful INSERT/UPDATE even if an AFTER trigger
        # restores a prior value or removes the operation. All effects,
        # including the observed clock, must roll back as one transaction.
        faults = (
            ("UPDATE", "clock_floor", "UPDATE clock_floor SET observed=OLD.observed;"),
            ("INSERT", "operation", "UPDATE enrollment SET quarantine=1;"),
            ("INSERT", "operation", "UPDATE challenge SET consumed=0;"),
            ("INSERT", "operation", "DELETE FROM operation WHERE op=NEW.op;"),
            ("INSERT", "operation", "UPDATE clock_floor SET observed=0;"),
        )
        before = self.snapshot()
        for event, table, action in faults:
            with self.subTest(action=action):
                with sqlite3.connect(self.path) as db:
                    db.execute(f"CREATE TRIGGER false_success AFTER {event} ON {table} "
                               f"BEGIN {action} END")
                try:
                    with self.assertRaisesRegex(ValueError, "AUTHORITY_PROVIDER_WRITE_MISMATCH"):
                        self.commit()
                    self.assertEqual(self.snapshot(), before)
                    with sqlite3.connect(self.path) as db:
                        self.assertEqual(db.execute(
                            "SELECT observed FROM clock_floor").fetchone(), (0,))
                finally:
                    with sqlite3.connect(self.path) as db:
                        db.execute("DROP TRIGGER false_success")
        self.assertEqual(self.commit(), CommittedOnly(self.f.plan().record))
        self.assertEqual(self.commit(now=200), HistoricalOnly(self.f.plan().record))

    def test_clock_only_paths_reject_cross_write_corruption(self):
        def floor():
            with sqlite3.connect(self.path) as db:
                return db.execute("SELECT observed FROM clock_floor").fetchone()[0]

        def reject_faults(actions, now):
            before, before_floor = self.snapshot(), floor()
            for action in actions:
                with self.subTest(now=now, action=action):
                    with sqlite3.connect(self.path) as db:
                        db.execute("CREATE TRIGGER corrupt_clock AFTER UPDATE ON clock_floor "
                                   f"BEGIN {action} END")
                    try:
                        with self.assertRaisesRegex(ValueError, "AUTHORITY_PROVIDER_WRITE_MISMATCH"):
                            self.commit(now=now)
                        self.assertEqual(self.snapshot(), before)
                        self.assertEqual(floor(), before_floor)
                    finally:
                        with sqlite3.connect(self.path) as db:
                            db.execute("DROP TRIGGER corrupt_clock")

        common = ("UPDATE enrollment SET quarantine=1;",
                  "DELETE FROM challenge;")
        # Expired requests normally commit only the observed time; corruption
        # must roll back that time too, rather than report normal expiry.
        reject_faults(common + ("UPDATE challenge SET consumed=1;",), 100)
        expected = self.f.plan().record
        self.assertEqual(self.commit(), CommittedOnly(expected))
        # Exact retry normally commits only the observed time and returns the
        # existing receipt. It must never acknowledge an erased receipt.
        reject_faults(common + ("UPDATE challenge SET consumed=0;",
                                "DELETE FROM operation;"), 200)
        after = self.snapshot()
        self.assertEqual(self.commit(now=200), HistoricalOnly(expected))
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(floor(), 200)

    def test_expiry_and_principal_reject_without_mutation(self):
        before = self.snapshot()
        for kwargs in (dict(now=100), dict(principal="0" * 64)):
            with self.assertRaises(ValueError):
                self.commit(**kwargs)
            self.assertEqual(self.snapshot(), before)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor").fetchone(), (100,))

    def test_two_exact_concurrent_requests_one_commit_one_history(self):
        barrier = Barrier(2, timeout=5)
        def worker():
            barrier.wait()
            return self.commit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
        self.assertCountEqual([type(x) for x in results],
                              [CommittedOnly, HistoricalOnly])
        self.assertEqual(results[0].record, results[1].record)
        self.assertEqual(len(self.snapshot()[2]), 1)

    def test_competing_predecessor_only_one_commits(self):
        other = replace(self.f.request, challenge="4" * 64,
                        proposal=replace(self.f.request.proposal,
                                         operation_id="5" * 64))
        self.add_challenge(replace(self.f.challenge, challenge=other.challenge,
                           proposal_digest=other.proposal.comparison_digest()))
        barrier = Barrier(2, timeout=5)
        def worker(request):
            barrier.wait()
            try:
                return self.commit(request)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker, req) for req in (self.f.request, other)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual(sum(type(x) is CommittedOnly for x in results), 1)
        self.assertIn("AUTHORITY_PROVIDER_PREDECESSOR_MISMATCH", results)
        snap = self.snapshot()
        self.assertEqual(sum(row[-1] for row in snap[1]), 1)
        self.assertEqual(len(snap[2]), 1)


    def _abrupt_process_recovery(self, journal_mode):
        # Child executes the same application orchestration and fixture adapter,
        # not a transcription. Exit bypasses rollback/finally/connection close.
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "PRAGMA journal_mode=" + journal_mode).fetchone()[0],
                journal_mode.lower())
        before = self.snapshot()
        expected = self.f.plan().record
        child = """
import sys
sys.path.insert(0, sys.argv[1])
from test_session_authority_provider_plan import ProviderPlanTest, _FixtureStore
from alphora.session_authority_provider_store import commit_provider_cas
fixture = ProviderPlanTest()
fixture.setUp()
commit_provider_cas(_FixtureStore(sys.argv[2], fault=sys.argv[3]),
                    fixture.request,
                    authenticated_principal_digest=fixture.enrollment.principal_digest)
raise AssertionError("fault hook did not terminate child")
"""
        for fault in ("crash_state", "crash_challenge", "crash_operation",
                      "crash_after_commit"):
            with self.subTest(journal_mode=journal_mode, fault=fault):
                result = subprocess.run(
                    [sys.executable, "-c", child,
                     str(Path(__file__).resolve().parent), self.path, fault],
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 73,
                                 result.stdout + result.stderr)
                # Each snapshot opens a fresh database connection.
                if fault != "crash_after_commit":
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(self.snapshot(), before)
                else:
                    after = self.snapshot()
                    self.assertEqual(after[0][0][5],
                                     self.f.drained.canonical_bytes())
                    self.assertEqual(after[1][0][-1], 1)
                    self.assertEqual(after[2], ((self.scope,
                        self.f.request.proposal.operation_id,
                        self.f.challenge.challenge, expected.request_bytes,
                        expected.receipt_bytes),))
                    self.assertEqual(self.commit(now=200),
                                     HistoricalOnly(expected))
                    self.assertEqual(self.snapshot(), after)
                    self.assertEqual(self.commit(now=200),
                                     HistoricalOnly(expected))
                    self.assertEqual(self.snapshot(), after)

    def test_abrupt_process_recovery_delete_journal(self):
        self._abrupt_process_recovery("DELETE")

    def test_abrupt_process_recovery_wal_journal(self):
        self._abrupt_process_recovery("WAL")

    def test_cross_enrollment_same_keys_are_isolated(self):
        # Distinct enrolled scopes deliberately reuse challenge/operation IDs.
        e = self.f.enrollment
        other = replace(e, enrollment_digest="8" * 64,
                        principal_digest="9" * 64, account_digest="0" * 64,
                        current=replace(e.current, account_digest="0" * 64))
        proposal = replace(self.f.request.proposal, expected=other.current,
                           successor=replace(other.current, sequence=2,
                                             draining=True))
        request = replace(self.f.request, enrollment_digest=other.enrollment_digest,
                          principal_digest=other.principal_digest,
                          proposal=proposal)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO enrollment VALUES (?,?,?,?,?,?,0)",
                       (other.authority_id, other.enrollment_digest,
                        other.principal_digest, other.account_digest,
                        other.generation, other.current.canonical_bytes()))
        self.add_challenge(replace(self.f.challenge,
            enrollment_digest=other.enrollment_digest,
            principal_digest=other.principal_digest,
            proposal_digest=proposal.comparison_digest()))
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.commit(request)
        self.assertEqual(self.snapshot(), before)
        first = self.commit()
        after_first = self.snapshot()
        with self.assertRaises(ValueError):
            self.commit(self.f.request, principal=other.principal_digest)
        self.assertEqual(self.snapshot(), after_first)
        second = self.commit(request, principal=other.principal_digest)
        self.assertIs(type(first), CommittedOnly)
        self.assertIs(type(second), CommittedOnly)
        self.assertNotEqual(first.record, second.record)
        after = self.snapshot()
        self.assertEqual(len(after[2]), 2)
        self.assertEqual({row[0] for row in after[2]},
                         {self.scope, other.enrollment_digest})
        self.assertEqual(self.commit(now=200), HistoricalOnly(first.record))
        self.assertEqual(self.commit(request, now=200,
            principal=other.principal_digest), HistoricalOnly(second.record))
        self.assertEqual(self.snapshot(), after)


    def issue(self, *, fault=None, now=99, **changes):
        from alphora.session_authority_provider_issuance import issue_provider_challenge
        args = dict(authority_id=self.f.enrollment.authority_id,
                    enrollment_digest=self.scope,
                    authenticated_principal_digest=self.f.enrollment.principal_digest,
                    proposal=self.f.request.proposal)
        args.update(changes)
        return issue_provider_challenge(
            _FixtureStore(self.path, fault=fault, now=now), **args)

    def test_provider_issued_challenge_is_durable_and_exactly_consumable(self):
        from unittest.mock import patch
        before = self.snapshot()
        with patch("alphora.session_authority_provider_issuance.secrets.token_hex",
                   return_value="4" * 64) as nonce:
            c = self.issue()
            nonce.assert_called_once_with(32)
        self.assertEqual(c, replace(self.f.challenge, challenge="4" * 64,
                                    expires_at=159))
        after = self.snapshot()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])
        self.assertEqual(len(after[1]), len(before[1]) + 1)
        with patch("alphora.session_authority_provider_issuance.secrets.token_hex",
                   return_value=c.challenge):
            with self.assertRaisesRegex(ValueError, "NONCE_COLLISION"):
                self.issue()
        self.assertEqual(self.snapshot(), after)
        request = replace(self.f.request, challenge=c.challenge)
        with self.assertRaises(ValueError):
            self.commit(replace(request, proposal=replace(
                request.proposal, operation_id="5" * 64)), now=158)
        self.assertEqual(self.snapshot(), after)
        result = self.commit(request, now=158)
        self.assertIs(type(result), CommittedOnly)
        committed = self.snapshot()
        self.assertEqual(self.commit(request, now=200), HistoricalOnly(result.record))
        with self.assertRaises(ValueError):
            self.issue()
        self.assertEqual(self.snapshot(), committed)

    def test_expiry_observation_survives_reopen_and_clock_rollback(self):
        c = self.issue()
        request = replace(self.f.request, challenge=c.challenge)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "CHALLENGE_UNAVAILABLE"):
            self.commit(request, now=159)
        self.assertEqual(self.snapshot(), before)
        # Fresh transaction/connection: observed expiry may not be undone.
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor WHERE singleton=1"
            ).fetchone(), (159,))
        for now in (158, 99):
            with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
                self.commit(request, now=now)
            with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
                self.issue(now=now)
        with self.assertRaisesRegex(ValueError, "CHALLENGE_UNAVAILABLE"):
            self.commit(request, now=159)
        self.assertEqual(self.snapshot(), before)

    def test_provider_clock_floor_spans_enrollments_after_reopen(self):
        # Observe expiry in A; B must not accept a lower time even if B has
        # never been accessed. Enrollment insertion cannot reset the floor.
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "CHALLENGE_UNAVAILABLE"):
            self.commit(now=100)
        self.assertEqual(self.snapshot(), before)
        e = self.f.enrollment
        other = replace(e, enrollment_digest="8" * 64,
                        principal_digest="9" * 64, account_digest="0" * 64,
                        current=replace(e.current, account_digest="0" * 64))
        proposal = replace(self.f.request.proposal, expected=other.current,
                           successor=replace(other.current, sequence=2,
                                             draining=True))
        request = replace(self.f.request, enrollment_digest=other.enrollment_digest,
                          principal_digest=other.principal_digest,
                          proposal=proposal)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO enrollment VALUES (?,?,?,?,?,?,0)",
                       (other.authority_id, other.enrollment_digest,
                        other.principal_digest, other.account_digest,
                        other.generation, other.current.canonical_bytes()))
        self.add_challenge(replace(self.f.challenge,
            enrollment_digest=other.enrollment_digest,
            principal_digest=other.principal_digest,
            proposal_digest=proposal.comparison_digest()))
        after = self.snapshot()
        with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
            self.commit(request, now=99, principal=other.principal_digest)
        with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
            self.issue(now=99, enrollment_digest=other.enrollment_digest,
                       authenticated_principal_digest=other.principal_digest,
                       proposal=proposal)
        with self.assertRaisesRegex(ValueError, "CHALLENGE_UNAVAILABLE"):
            self.commit(request, now=100, principal=other.principal_digest)
        self.assertEqual(self.snapshot(), after)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor WHERE singleton=1"
            ).fetchone(), (100,))

    def test_clock_floor_missing_conflicting_or_unauthorized_fails_closed(self):
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.commit(now=200, principal="0" * 64)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor WHERE singleton=1"
            ).fetchone(), (0,))
        with self.assertRaises(ValueError):
            self.commit(fault="zero_clock")
        self.assertEqual(self.snapshot(), before)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor WHERE singleton=1"
            ).fetchone(), (0,))
            db.execute("DELETE FROM clock_floor WHERE singleton=1")
        with self.assertRaisesRegex(ValueError, "TIME_INVALID"):
            self.commit()
        with self.assertRaisesRegex(ValueError, "TIME_INVALID"):
            self.issue()
        self.assertEqual(self.snapshot(), before)

    def test_issuance_rejects_scope_quarantine_clock_and_failed_commit(self):
        before = self.snapshot()
        for changes in (
            dict(authority_id="0" * 64),
            dict(enrollment_digest="0" * 64),
            dict(authenticated_principal_digest="0" * 64),
            dict(now=True), dict(now=-1), dict(now=2**63 - 1),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.issue(**changes)
            self.assertEqual(self.snapshot(), before)
        for fault in ("issue", "zero_issue"):
            with self.subTest(fault=fault), self.assertRaises((ValueError, RuntimeError)):
                self.issue(fault=fault)
            self.assertEqual(self.snapshot(), before)
        with self.assertRaisesRegex(RuntimeError, "lost reply"):
            self.issue(fault="lost_reply")
        after = self.snapshot()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])
        self.assertEqual(len(after[1]), len(before[1]) + 1)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE enrollment SET quarantine=1 WHERE scope=?", (self.scope,))
        quarantined = self.snapshot()
        with self.assertRaises(ValueError):
            self.issue()
        self.assertEqual(self.snapshot(), quarantined)


    def test_issuance_rejects_false_success_and_rolls_back_clock(self):
        from unittest.mock import patch
        module = "alphora.session_authority_provider_issuance"
        before = self.snapshot()
        faults = (
            ("UPDATE", "clock_floor", "UPDATE enrollment SET quarantine=1;"),
            ("INSERT", "challenge", "DELETE FROM challenge WHERE challenge=NEW.challenge;"),
            ("INSERT", "challenge", "UPDATE challenge SET expiry=NEW.expiry+1 "
             "WHERE challenge=NEW.challenge;"),
            ("INSERT", "challenge", "UPDATE enrollment SET quarantine=1;"),
            ("INSERT", "challenge", "UPDATE clock_floor SET observed=0;"),
            ("INSERT", "challenge", "DELETE FROM challenge WHERE challenge<>NEW.challenge;"),
        )
        for event, table, action in faults:
            with self.subTest(action=action):
                with sqlite3.connect(self.path) as db:
                    db.execute(f"CREATE TRIGGER false_issuance AFTER {event} ON {table} "
                               f"BEGIN {action} END")
                try:
                    with patch(module + ".secrets.token_hex", return_value="4" * 64):
                        with self.assertRaisesRegex(
                                ValueError, "AUTHORITY_PROVIDER_WRITE_MISMATCH"):
                            self.issue()
                    self.assertEqual(self.snapshot(), before)
                    with sqlite3.connect(self.path) as db:
                        self.assertEqual(db.execute(
                            "SELECT observed FROM clock_floor").fetchone(), (0,))
                finally:
                    with sqlite3.connect(self.path) as db:
                        db.execute("DROP TRIGGER false_issuance")
        # The same proposal is still issuable after each failed transaction.
        with patch(module + ".secrets.token_hex", return_value="4" * 64):
            challenge = self.issue()
        request = replace(self.f.request, challenge=challenge.challenge)
        result = self.commit(request, now=100)
        self.assertIs(type(result), CommittedOnly)
        self.assertEqual(self.commit(request, now=200), HistoricalOnly(result.record))

    def test_issuance_preserves_retained_history_across_clock_and_insert(self):
        from unittest.mock import patch
        module = "alphora.session_authority_provider_issuance"
        other = "8" * 64
        self.add_challenge(replace(self.f.challenge, enrollment_digest=other))
        record = self.f.plan().record
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO operation VALUES (?,?,?,?,?)",
                       (other, self.f.request.proposal.operation_id,
                        self.f.challenge.challenge,
                        record.request_bytes, record.receipt_bytes))
        before = self.snapshot()
        faults = (
            ("UPDATE", "clock_floor", "DELETE FROM challenge;"),
            ("UPDATE", "clock_floor", "UPDATE challenge SET expiry=expiry+1;"),
            ("UPDATE", "clock_floor", "DELETE FROM operation;"),
            ("UPDATE", "clock_floor", "UPDATE operation SET receipt=X'00';"),
            ("INSERT", "challenge", "UPDATE challenge SET expiry=expiry+1 "
             "WHERE challenge<>NEW.challenge;"),
            ("INSERT", "challenge", "UPDATE operation SET receipt=X'00';"),
        )
        for event, table, action in faults:
            # Check capacity denial as well as ordinary issuance on clock
            # writes; an insert trigger cannot run on a denied request.
            for limit in ((1, 4096) if table == "clock_floor" else (4096,)):
                with self.subTest(action=action, limit=limit):
                    with sqlite3.connect(self.path) as db:
                        db.execute(f"CREATE TRIGGER retained_fault AFTER {event} "
                                   f"ON {table} BEGIN {action} END")
                    try:
                        with patch(module + "._MAX_RETAINED_PER_ENROLLMENT", limit), \
                                patch(module + ".secrets.token_hex", return_value="4" * 64):
                            with self.assertRaisesRegex(
                                    ValueError, "AUTHORITY_PROVIDER_WRITE_MISMATCH"):
                                self.issue()
                        self.assertEqual(self.snapshot(), before)
                        with sqlite3.connect(self.path) as db:
                            self.assertEqual(db.execute(
                                "SELECT observed FROM clock_floor").fetchone(), (0,))
                    finally:
                        with sqlite3.connect(self.path) as db:
                            db.execute("DROP TRIGGER retained_fault")
        with patch(module + "._MAX_RETAINED_PER_ENROLLMENT", 1):
            with self.assertRaisesRegex(ValueError, "CAPACITY"):
                self.issue()
        self.assertEqual(self.snapshot(), before)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute(
                "SELECT observed FROM clock_floor").fetchone(), (99,))
        issued = self.issue()
        self.assertIs(type(issued), ProviderChallenge)
        self.assertEqual(self.snapshot()[2], before[2])

    def test_issuance_capacity_is_serialized_and_expiry_releases_active_only(self):
        from unittest.mock import patch
        module = "alphora.session_authority_provider_issuance"
        barrier = Barrier(2, timeout=5)
        def worker():
            barrier.wait()
            try:
                return self.issue()
            except ValueError as exc:
                return str(exc)
        with patch(module + "._MAX_ACTIVE_PER_ENROLLMENT", 2):
            # One seeded active challenge, exactly one of two concurrent
            # issuance attempts may add another.
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(worker) for _ in range(2)]
                results = [f.result(timeout=10) for f in futures]
            self.assertEqual(sum(type(x) is ProviderChallenge for x in results), 1)
            self.assertIn("AUTHORITY_ISSUANCE_CAPACITY", results)
            before = self.snapshot()
            with self.assertRaisesRegex(ValueError, "CAPACITY"):
                self.issue()
            self.assertEqual(self.snapshot(), before)
            # Exact seeded expiry frees active capacity, not retention.
            self.issue(now=100)
            self.assertEqual(len(self.snapshot()[1]), 3)
            with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
                self.issue(now=99)

    def test_issuance_retention_capacity_preserves_history_and_clock(self):
        from unittest.mock import patch
        module = "alphora.session_authority_provider_issuance"
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "COUNTS_INVALID"):
            self.issue(fault="invalid_counts")
        self.assertEqual(self.snapshot(), before)
        with patch(module + "._MAX_RETAINED_PER_ENROLLMENT", 1):
            # Even expired rows count toward retained capacity.
            with self.assertRaisesRegex(ValueError, "CAPACITY"):
                self.issue(now=100)
            self.assertEqual(self.snapshot(), before)
            with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
                self.commit(now=99)
        # The provider-wide bound includes other enrollments, and is
        # checked even if the requested enrollment is below its own limit.
        other_scope = "8" * 64
        self.add_challenge(replace(self.f.challenge, enrollment_digest=other_scope))
        with patch(module + "._MAX_RETAINED_PROVIDER", 2):
            with self.assertRaisesRegex(ValueError, "CAPACITY"):
                self.issue(now=100)
        # No challenge/receipt deletion, including at a later time.
        c = self.issue(now=100)
        request = replace(self.f.request, challenge=c.challenge)
        committed = self.commit(request, now=101)
        retained = self.snapshot()
        with patch(module + "._MAX_RETAINED_PROVIDER", 1):
            self.assertEqual(self.commit(request, now=200),
                             HistoricalOnly(committed.record))
        self.assertEqual(self.snapshot(), retained)


    def test_independent_admission_fence_blocks_after_ambiguous_commit(self):
        from alphora.session_authority_admission import GuardedProviderStore
        from alphora.session_authority_provider_issuance import issue_provider_challenge
        gate_path = self.path + ".gate"
        authority = self.f.enrollment.authority_id
        gate = _AdmissionGateFixture(gate_path, authority, provision=True)

        def guarded(*, fault=None, now=99):
            return GuardedProviderStore(_FixtureStore(self.path, fault=fault, now=now),
                _AdmissionGateFixture(gate_path, authority), authority_id=authority)

        principal = self.f.enrollment.principal_digest
        # Expiry is reported only after successful clock-floor commit.
        with self.assertRaises(ValueError):
            commit_provider_cas(guarded(now=100), self.f.request,
                                authenticated_principal_digest=principal)
        self.assertIsNone(gate.pending())
        issued = issue_provider_challenge(guarded(now=100), authority_id=authority,
            enrollment_digest=self.scope, authenticated_principal_digest=principal,
            proposal=self.f.request.proposal)
        self.assertIsNone(gate.pending())
        request = replace(self.f.request, challenge=issued.challenge)
        with self.assertRaisesRegex(RuntimeError, "lost reply"):
            commit_provider_cas(guarded(fault="lost_reply", now=101), request,
                                authenticated_principal_digest=principal)
        ticket = gate.pending()
        self.assertIsNotNone(ticket)
        self.assertEqual(len(self.snapshot()[2]), 1)
        # Even historical retry is fenced pending independent recovery.
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            commit_provider_cas(guarded(now=101), request,
                                authenticated_principal_digest=principal)
        self.assertEqual(gate.pending(), ticket)
        self.assertFalse(gate.confirm_committed(authority, "0" * 64))
        self.assertEqual(gate.pending(), ticket)

    def test_independent_admission_fence_survives_inner_clock_restore(self):
        from alphora.session_authority_admission import GuardedProviderStore
        from alphora.session_authority_provider_issuance import issue_provider_challenge
        gate_path = self.path + ".gate"
        authority = self.f.enrollment.authority_id
        gate = _AdmissionGateFixture(gate_path, authority, provision=True)
        principal = self.f.enrollment.principal_digest

        def issue(now):
            wrapped = GuardedProviderStore(_FixtureStore(self.path, now=now),
                _AdmissionGateFixture(gate_path, authority), authority_id=authority)
            return issue_provider_challenge(wrapped, authority_id=authority,
                enrollment_digest=self.scope, authenticated_principal_digest=principal,
                proposal=self.f.request.proposal)

        issue(99)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "CLOCK_ROLLBACK"):
            issue(98)
        ticket = gate.pending()
        self.assertIsNotNone(ticket)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE clock_floor SET observed=0")
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            issue(98)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(gate.pending(), ticket)


    def _guarded_process_death(self, fault):
        # Both databases are reopened by the parent after actual process death.
        # Separate files are synthetic storage, NOT independent administration.
        from alphora.session_authority_admission import GuardedProviderStore
        authority = self.f.enrollment.authority_id
        principal = self.f.enrollment.principal_digest
        gate_path = self.path + ".gate"
        gate = _AdmissionGateFixture(gate_path, authority, provision=True)
        before = self.snapshot()
        child = """
import os
import sys
from contextlib import contextmanager
sys.path.insert(0, sys.argv[1])
from test_session_authority_provider_plan import (
    ProviderPlanTest, _FixtureStore, _AdmissionGateFixture)
from alphora.session_authority_admission import GuardedProviderStore
from alphora.session_authority_provider_store import commit_provider_cas
fixture = ProviderPlanTest()
fixture.setUp()
fault = sys.argv[4]
class EntryCrashStore(_FixtureStore):
    @contextmanager
    def transaction(self):
        os._exit(73)
        yield  # pragma: no cover
store_type = EntryCrashStore if fault == "after_begin" else _FixtureStore
store = store_type(sys.argv[2], fault=fault)
authority = fixture.enrollment.authority_id
gate = _AdmissionGateFixture(sys.argv[3], authority)
wrapped = GuardedProviderStore(store, gate, authority_id=authority)
commit_provider_cas(wrapped, fixture.request,
                    authenticated_principal_digest=fixture.enrollment.principal_digest)
raise AssertionError("fault hook did not terminate child")
"""
        result = subprocess.run(
            [sys.executable, "-c", child, str(Path(__file__).resolve().parent),
             self.path, gate_path, fault], capture_output=True, text=True,
            timeout=20)
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        ticket = gate.pending()
        self.assertIsNotNone(ticket)
        after = self.snapshot()
        if fault == "crash_after_commit":
            expected = self.f.plan().record
            self.assertEqual(after[0][0][5], self.f.drained.canonical_bytes())
            self.assertEqual(after[1][0][-1], 1)
            self.assertEqual(after[2], ((self.scope,
                self.f.request.proposal.operation_id, self.f.challenge.challenge,
                expected.request_bytes, expected.receipt_bytes),))
        else:
            self.assertEqual(after, before)
        # Fresh wrappers cannot enter the provider, including exact retries.
        class ForbiddenStore:
            def transaction(self):
                raise AssertionError("pending gate admitted a provider transaction")
        for _ in range(2):
            wrapped = GuardedProviderStore(ForbiddenStore(),
                _AdmissionGateFixture(gate_path, authority), authority_id=authority)
            with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
                commit_provider_cas(wrapped, self.f.request,
                                    authenticated_principal_digest=principal)
            self.assertEqual(gate.pending(), ticket)
            self.assertEqual(self.snapshot(), after)

    def test_guarded_process_death_after_ticket_before_provider_entry(self):
        self._guarded_process_death("after_begin")

    def test_guarded_process_death_during_provider_write(self):
        self._guarded_process_death("crash_operation")

    def test_guarded_process_death_after_provider_commit(self):
        self._guarded_process_death("crash_after_commit")

    def test_guarded_concurrent_admission_excluded_before_provider_entry(self):
        from threading import Event
        from alphora.session_authority_admission import GuardedProviderStore
        authority = self.f.enrollment.authority_id
        principal = self.f.enrollment.principal_digest
        gate_path = self.path + ".gate"
        gate = _AdmissionGateFixture(gate_path, authority, provision=True)
        entered, release = Event(), Event()

        class HeldStore(_FixtureStore):
            @contextmanager
            def transaction(inner):
                entered.set()
                if not release.wait(10):
                    raise AssertionError("test did not release provider entry")
                with super().transaction() as tx:
                    yield tx

        class ForbiddenStore:
            def transaction(self):
                raise AssertionError("competing admission entered provider")

        def invoke(store):
            wrapped = GuardedProviderStore(store,
                _AdmissionGateFixture(gate_path, authority), authority_id=authority)
            return commit_provider_cas(wrapped, self.f.request,
                                       authenticated_principal_digest=principal)

        before = self.snapshot()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(invoke, HeldStore(self.path))
            try:
                self.assertTrue(entered.wait(5))
                ticket = gate.pending()
                self.assertIsNotNone(ticket)
                with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
                    invoke(ForbiddenStore())
                self.assertEqual(gate.pending(), ticket)
                self.assertEqual(self.snapshot(), before)
            finally:
                release.set()
            committed = future.result(timeout=15)
        self.assertIs(type(committed), CommittedOnly)
        self.assertIsNone(gate.pending())
        after = self.snapshot()
        self.assertEqual(len(after[2]), 1)
        self.assertEqual(invoke(_FixtureStore(self.path)),
                         HistoricalOnly(committed.record))
        self.assertEqual(self.snapshot(), after)
        self.assertIsNone(gate.pending())


class _AdmissionGateFixture:
    """Separate SQLite file for synthetic tests only, not independent trust."""
    def __init__(self, path, authority, *, provision=False):
        self.path = path
        self.authority = authority
        if provision:
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE gate (authority TEXT PRIMARY KEY, ticket TEXT)")
                db.execute("INSERT INTO gate VALUES (?,NULL)", (authority,))

    def begin(self, authority_id):
        from secrets import token_hex
        ticket = token_hex(32)
        with sqlite3.connect(self.path) as db:
            n = db.execute("UPDATE gate SET ticket=? WHERE authority=? "
                           "AND ticket IS NULL", (ticket, authority_id)).rowcount
            if n != 1:
                raise ValueError("ADMISSION_BLOCKED")
        return ticket

    def confirm_committed(self, authority_id, ticket):
        with sqlite3.connect(self.path) as db:
            n = db.execute("UPDATE gate SET ticket=NULL WHERE authority=? "
                           "AND ticket=?", (authority_id, ticket)).rowcount
        return n == 1

    def pending(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT ticket FROM gate WHERE authority=?",
                              (self.authority,)).fetchone()[0]
