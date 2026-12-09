"""Actual SQLite components with synthetic, non-authenticated authority."""
from decimal import Decimal
from pathlib import Path
import sqlite3
import multiprocessing
import os
import shutil
import tempfile
import unittest

from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_guarded_cutover import stage_guarded_equity_cutover
from alphora.session_equity_migration_authority import (
    OfflineConfirmationAttemptJournal, OfflineMigrationAuthority,
    OwnedOfflineConfirmationJournal,
)
from alphora.session_equity_migration_confirmation import confirm_guarded_migration_offline
from alphora.session_equity_migration_confirmation import inspect_consumed_guarded_migration_offline
from alphora.session_equity_migration_proof import GuardedMigrationPlan, migration_reply_bytes
from alphora.session_equity_migration_recovery import migration_schema_digest, migration_status_bytes
from alphora.session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)


def _exit_after_durable_attempt(book_path, attempt_path, authority_path, plan,
                                predecessor_schema, successor_schema):
    """Spawned child: terminate after the claim commit, before CAS transport."""
    with sqlite3.connect(attempt_path, isolation_level=None, timeout=0) as attempts:
        with sqlite3.connect(authority_path, isolation_level=None, timeout=0) as authority_db:
            journal = OfflineConfirmationAttemptJournal(attempts)
            authority = OfflineMigrationAuthority(authority_db)

            class Transport:
                def read_migration_status(self, pinned, challenge):
                    authority.verify(pinned, expected_phase="PENDING")
                    return "PENDING", migration_status_bytes(
                        pinned, challenge, phase="PENDING")

                def confirm_migration(self, pinned, challenge):
                    raise AssertionError("transport must never be reached")

            def consume_then_exit(pinned):
                if journal.consume(pinned) is not True:
                    raise AssertionError("claim was not consumed")
                os._exit(73)

            confirm_guarded_migration_offline(
                book_path, pinned_plan=plan,
                predecessor_schema=predecessor_schema,
                successor_schema=successor_schema, transport=Transport(),
                expected_phase="PENDING",
                consume_confirmation_attempt=consume_then_exit,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == plan.identity and path == Path(book_path).resolve())
    raise AssertionError("child returned instead of terminating")


class SerializedMigrationConfirmationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "book.sqlite"
        self.db = self.open_book(self.path, False)
        new = self.open_book(Path(folder.name) / "new.sqlite", True)
        def schema(db):
            return tuple(db.execute(
                "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
                "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
        self.v1, self.v2 = schema(self.db), schema(new)
        self.db.execute("BEGIN IMMEDIATE")
        old_digest = equity_witness_checkpoint_digest(self.db, expected_schema=self.v1)
        self.db.rollback()
        new.execute("BEGIN IMMEDIATE")
        new_digest = guarded_equity_witness_checkpoint_digest(new, expected_schema=self.v2)
        new.rollback()
        self.identity = CombinedCheckpointIdentity("a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.plan = GuardedMigrationPlan(
            self.identity, "e"*64, 4, migration_schema_digest(self.v1),
            old_digest, migration_schema_digest(self.v2), new_digest)
        self.attempt_path = self.path.with_name("attempt.sqlite")
        attempt_db = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(attempt_db.close)
        self.attempt_journal = OfflineConfirmationAttemptJournal(attempt_db)
        self.attempt_journal.enroll(self.plan)
        # Synthetic independent restore-domain fixture; not a production
        # authenticated authority.
        independent_db = sqlite3.connect(
            self.path.with_name("independent-attempt.sqlite"),
            isolation_level=None, timeout=0)
        self.addCleanup(independent_db.close)
        self.independent_attempt = OfflineConfirmationAttemptJournal(independent_db)
        self.independent_attempt.enroll(self.plan)
        self.phase = "PENDING"
        self.confirm_calls = 0
        self.lose_reply = False
        self.stale_status = False
        self.file_allowed = True

    def open_book(self, path, guarded):
        db = sqlite3.connect(path, isolation_level=None, timeout=0)
        self.addCleanup(db.close)
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF", "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        checkpoint = SessionEquityCheckpoint(db)
        checkpoint.bootstrap("2026-12-07", Decimal("100000"), "a"*64,
                             proven_new_book=True, guarded_schema=guarded)
        checkpoint.observe(session_id="2026-12-07", equity=Decimal("98000"),
                           receipt="b"*64, expected_revision=0,
                           reconciled=True, marks_verified=True)
        return db

    def stage(self):
        self.db.execute("BEGIN IMMEDIATE")
        stage_guarded_equity_cutover(
            self.db, predecessor_schema=self.v1,
            predecessor_digest=self.plan.predecessor_digest,
            successor_schema=self.v2, successor_digest=self.plan.successor_digest)

    def read_migration_status(self, plan, challenge):
        self.assertEqual(plan, self.plan)
        return self.phase, migration_status_bytes(plan, challenge, phase=self.phase)

    def confirm_migration(self, plan, challenge):
        self.assertEqual(plan, self.plan)
        self.assertEqual(self.phase, "PENDING")
        self.confirm_calls += 1
        # The same financial writer reservation must still exclude a
        # different connection during the authority CAS.
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self.db.execute("BEGIN IMMEDIATE")
        if not self.stale_status:
            self.phase = "CONFIRMED"
        if self.lose_reply:
            raise RuntimeError("synthetic response lost")
        return migration_reply_bytes(plan, challenge, phase="CONFIRMED")

    def confirm(self, expected_phase="PENDING"):
        return confirm_guarded_migration_offline(
            self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
            successor_schema=self.v2, transport=self, expected_phase=expected_phase,
            consume_confirmation_attempt=self.attempt_journal.consume,
            hold_consumed_attempt=self.attempt_journal.hold_consumed,
            verify_proof=lambda identity, message, proof:
                identity == self.identity.gate_identity_digest and message == proof,
            verify_file_enrollment=lambda identity, path:
                self.file_allowed and identity == self.identity and path == self.path.resolve())

    def test_serialized_confirmation_and_lost_reply_recovery(self):
        self.stage()
        self.db.commit()
        self.lose_reply = True
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 1)
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(self.confirm_calls, 1)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_refuse_legacy_staged_and_unenrolled_file(self):
        with self.assertRaisesRegex(ValueError, "NOT_COMMITTED"):
            self.confirm()
        self.stage()
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self.confirm()
        self.db.commit()
        self.file_allowed = False
        with self.assertRaisesRegex(ValueError, "FILE_IDENTITY"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 0)

    def test_confirmation_proof_without_confirmed_status_is_rejected(self):
        self.stage()
        self.db.commit()
        self.stale_status = True
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 1)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_recovery_phase_pin_refuses_pending_and_never_replays_cas(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        # The transport returns a confirmation proof, but its subsequent
        # status remains PENDING. Recovery must not repeat the ambiguous CAS.
        self.stale_status = True
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 1)
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            self.confirm("CONFIRMED")
        self.assertEqual(self.confirm_calls, 1)
        self.assertEqual(self.phase, "PENDING")
        # A trusted caller must explicitly pin CONFIRMED after independent
        # reconciliation. Neither a stale PENDING nor invalid pin can succeed.
        self.phase = "CONFIRMED"
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            self.confirm("PENDING")
        with self.assertRaisesRegex(ValueError, "PHASE_PIN_REQUIRED"):
            self.confirm(None)
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(self.confirm_calls, 1)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_durable_authority_cas_composes_with_serialized_confirmation(self):
        # Separate real SQLite stores; phase pin and proof oracle are synthetic
        # test fixtures, not authenticated independent production authority.
        authority_path = self.path.with_name("authority.sqlite")
        authority_db = sqlite3.connect(authority_path, isolation_level=None, timeout=0)
        self.addCleanup(authority_db.close)
        authority = OfflineMigrationAuthority(authority_db)
        authority.enroll(self.plan)
        authority.advance(self.plan, expected_phase="READY")
        fixture = self

        class Transport:
            phase = "PENDING"
            calls = 0

            def read_migration_status(self, plan, challenge):
                # Verify the independently supplied fixture phase, not a phase
                # inferred by reading the authority file.
                fixture.assertEqual(plan, fixture.plan)
                authority.verify(plan, expected_phase=self.phase)
                return self.phase, migration_status_bytes(plan, challenge, phase=self.phase)

            def confirm_migration(self, plan, challenge):
                fixture.assertEqual(plan, fixture.plan)
                self.calls += 1
                with fixture.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    fixture.db.execute("BEGIN IMMEDIATE")
                authority.advance(plan, expected_phase="PENDING")
                # Observe the actual authority commit through another connection
                # before simulating a lost transport response.
                reopened = sqlite3.connect(authority_path, isolation_level=None, timeout=0)
                try:
                    OfflineMigrationAuthority(reopened).verify(plan, expected_phase="CONFIRMED")
                finally:
                    reopened.close()
                self.phase = "CONFIRMED"
                raise RuntimeError("durable CAS reply lost")

        transport = Transport()

        def confirm(expected_phase="PENDING"):
            return confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=transport, expected_phase=expected_phase,
                consume_confirmation_attempt=self.attempt_journal.consume,
                hold_consumed_attempt=self.attempt_journal.hold_consumed,
                verify_proof=lambda identity, message, proof:
                    identity == self.identity.gate_identity_digest and message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == self.identity and path == self.path.resolve())

        with self.assertRaisesRegex(ValueError, "NOT_COMMITTED"):
            confirm()
        authority.verify(self.plan, expected_phase="PENDING")
        self.assertEqual(transport.calls, 0)
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        with self.assertRaisesRegex(RuntimeError, "durable CAS reply lost"):
            confirm()
        authority.verify(self.plan, expected_phase="CONFIRMED")
        self.assertEqual(confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(transport.calls, 1)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        # A stale independent pin must fail instead of silently refreshing.
        transport.phase = "PENDING"
        with self.assertRaisesRegex(ValueError, "AUTHORITY_MISMATCH"):
            confirm("CONFIRMED")
        self.assertEqual(transport.calls, 1)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_reject_hard_linked_financial_file_before_confirmation(self):
        self.stage()
        self.db.commit()
        alias = self.path.with_name("alias.sqlite")
        os.link(self.path, alias)
        with self.assertRaisesRegex(ValueError, "FILE_IDENTITY"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(self.phase, "PENDING")
        alias.unlink()
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)

    def test_reject_same_digest_file_replacement_during_enrollment(self):
        self.stage()
        self.db.commit()
        replacement = self.path.with_name("replacement.sqlite")
        displaced = self.path.with_name("displaced.sqlite")
        shutil.copyfile(self.path, replacement)
        before = tuple(self.db.iterdump())

        def replace_file(identity, path):
            self.assertEqual(identity, self.identity)
            self.assertEqual(path, self.path.resolve())
            self.path.rename(displaced)
            replacement.rename(self.path)
            return True

        try:
            with self.assertRaisesRegex(ValueError, "FILE_IDENTITY"):
                confirm_guarded_migration_offline(
                    self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                    successor_schema=self.v2, transport=self, expected_phase="PENDING",
                    consume_confirmation_attempt=self.attempt_journal.consume,
                    hold_consumed_attempt=self.attempt_journal.hold_consumed,
                    verify_proof=lambda identity, message, proof: message == proof,
                    verify_file_enrollment=replace_file)
            self.assertEqual(self.confirm_calls, 0)
            self.assertEqual(self.phase, "PENDING")
        finally:
            if displaced.exists():
                self.path.unlink(missing_ok=True)
                displaced.rename(self.path)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)

    def test_post_cas_file_replacement_requires_explicit_recovery(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        enrolled_stat = self.path.stat()
        replacement = self.path.with_name("post-cas-replacement.sqlite")
        displaced = self.path.with_name("post-cas-displaced.sqlite")
        shutil.copyfile(self.path, replacement)
        authority_path = self.path.with_name("post-cas-authority.sqlite")
        authority_db = sqlite3.connect(authority_path, isolation_level=None, timeout=0)
        self.addCleanup(authority_db.close)
        authority = OfflineMigrationAuthority(authority_db)
        authority.enroll(self.plan)
        authority.advance(self.plan, expected_phase="READY")
        fixture = self

        class Transport:
            phase = "PENDING"
            reads = 0
            calls = 0

            def read_migration_status(self, plan, challenge):
                self.reads += 1
                authority.verify(plan, expected_phase=self.phase)
                return self.phase, migration_status_bytes(plan, challenge, phase=self.phase)

            def confirm_migration(self, plan, challenge):
                self.calls += 1
                authority.advance(plan, expected_phase="PENDING")
                self.phase = "CONFIRMED"
                fixture.path.rename(displaced)
                replacement.rename(fixture.path)
                return migration_reply_bytes(plan, challenge, phase="CONFIRMED")

        transport = Transport()

        def enrolled(identity, path):
            current = path.stat()
            return (identity == self.identity
                    and (current.st_dev, current.st_ino)
                    == (enrolled_stat.st_dev, enrolled_stat.st_ino))

        def attempt(expected_phase="PENDING"):
            return confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=transport, expected_phase=expected_phase,
                consume_confirmation_attempt=self.attempt_journal.consume,
                hold_consumed_attempt=self.attempt_journal.hold_consumed,
                verify_proof=lambda identity, message, proof:
                    identity == self.identity.gate_identity_digest and message == proof,
                verify_file_enrollment=enrolled)

        try:
            with self.assertRaisesRegex(ValueError, "FILE_IDENTITY"):
                attempt()
            self.assertEqual(transport.calls, 1)
            # Do not request a fresh status proof using the displaced handle.
            self.assertEqual(transport.reads, 1)
            authority.verify(self.plan, expected_phase="CONFIRMED")
            # Even a byte-identical substitute must not be accepted.
            with self.assertRaisesRegex(ValueError, "FILE_IDENTITY"):
                attempt()
            self.assertEqual(transport.reads, 1)
            self.assertEqual(transport.calls, 1)
        finally:
            if displaced.exists():
                self.path.unlink(missing_ok=True)
                displaced.rename(self.path)

        # Explicit recovery with the enrolled original and a separate status
        # observation must not replay the already committed authority CAS.
        self.assertEqual(attempt("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(transport.reads, 3)
        self.assertEqual(transport.calls, 1)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_consumed_attempt_refuses_pending_replay_after_cold_reopen(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        # The authority still reports PENDING after a lost/ambiguous reply.
        # A fresh caller must not be able to repeat the transport CAS merely
        # by supplying the same expected phase after restarting.
        self.stale_status = True
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 1)
        self.assertEqual(self.phase, "PENDING")
        fresh_db = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(fresh_db.close)
        self.attempt_journal = OfflineConfirmationAttemptJournal(fresh_db)
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_CONSUMED"):
            self.confirm()
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_ENROLLED"):
            self.attempt_journal.enroll(self.plan)
        self.assertEqual(self.confirm_calls, 1)
        # Read-only confirmed recovery cannot consume a second attempt.
        self.phase = "CONFIRMED"
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(self.confirm_calls, 1)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_process_death_after_attempt_commit_before_transport(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        authority_path = self.path.with_name("kill-authority.sqlite")
        with sqlite3.connect(authority_path, isolation_level=None, timeout=0) as db:
            authority = OfflineMigrationAuthority(db)
            authority.enroll(self.plan)
            authority.advance(self.plan, expected_phase="READY")
        db.close()

        # Spawn, rather than fork, to avoid inherited SQLite connections.
        child = multiprocessing.get_context("spawn").Process(
            target=_exit_after_durable_attempt,
            args=(self.path, self.attempt_path, authority_path,
                  self.plan, self.v1, self.v2))
        child.start()
        try:
            child.join(20)
            self.assertEqual(child.exitcode, 73)
        finally:
            if child.is_alive():
                child.kill()
                child.join(5)
            child.close()

        # All observations below use fresh connections after actual process
        # death. Never create a new journal to recover a consumed attempt.
        fresh_book = sqlite3.connect(self.path, isolation_level=None, timeout=0)
        fresh_attempts = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        fresh_authority = sqlite3.connect(authority_path, isolation_level=None, timeout=0)
        for connection in (fresh_book, fresh_attempts, fresh_authority):
            self.addCleanup(connection.close)
        authority = OfflineMigrationAuthority(fresh_authority)
        authority.verify(self.plan, expected_phase="PENDING")
        journal = OfflineConfirmationAttemptJournal(fresh_attempts)
        calls = []

        class Transport:
            def read_migration_status(self, pinned, challenge):
                authority.verify(pinned, expected_phase="PENDING")
                return "PENDING", migration_status_bytes(
                    pinned, challenge, phase="PENDING")

            def confirm_migration(self, pinned, challenge):
                calls.append(pinned)
                raise AssertionError("recovery attempted transport CAS")

        def attempt(phase):
            return confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan,
                predecessor_schema=self.v1, successor_schema=self.v2,
                transport=Transport(), expected_phase=phase,
                consume_confirmation_attempt=journal.consume,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == self.identity and path == self.path.resolve())

        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_CONSUMED"):
            attempt("PENDING")
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            attempt("CONFIRMED")
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_ENROLLED"):
            journal.enroll(self.plan)
        self.assertEqual(calls, [])
        authority.verify(self.plan, expected_phase="PENDING")
        self.assertEqual(tuple(fresh_book.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(fresh_book).snapshot().halted)
        fresh_book.execute("BEGIN IMMEDIATE")
        fresh_book.rollback()

    def test_consumed_attempt_read_only_operator_observation(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())

        def inspect(phase):
            return inspect_consumed_guarded_migration_offline(
                self.path, pinned_plan=self.plan,
                predecessor_schema=self.v1, successor_schema=self.v2,
                transport=self, expected_phase=phase,
                hold_consumed_attempt=self.attempt_journal.hold_consumed,
                verify_proof=lambda identity, message, proof:
                    identity == self.identity.gate_identity_digest and message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == self.identity and path == self.path.resolve())

        with self.assertRaisesRegex(ValueError, "CONSUMED_PIN_MISMATCH"):
            inspect("PENDING")
        self.assertTrue(self.attempt_journal.consume(self.plan))
        # Repeated observation is read-only, even when a consumed attempt
        # is stranded in PENDING. Never invoke the transport CAS.
        self.assertEqual(inspect("PENDING"), "PENDING_SUCCESSOR")
        self.assertEqual(inspect("PENDING"), "PENDING_SUCCESSOR")
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            inspect("CONFIRMED")
        self.phase = "CONFIRMED"
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            inspect("PENDING")
        self.assertEqual(inspect("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertTrue(self.attempt_journal.verify_consumed(self.plan))
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)

    def test_confirmed_recovery_requires_exact_consumed_journal(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        # CONFIRMED is insufficient if the retained attempt journal was
        # never consumed or was restored.
        self.phase = "CONFIRMED"
        fresh_db = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(fresh_db.close)
        self.attempt_journal = OfflineConfirmationAttemptJournal(fresh_db)
        saved = fresh_db.execute("SELECT payload FROM confirmation_attempt").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "CONSUMED_PIN_MISMATCH"):
            self.confirm("CONFIRMED")
        self.assertTrue(self.attempt_journal.consume(self.plan))
        journal_before = tuple(fresh_db.iterdump())
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(tuple(fresh_db.iterdump()), journal_before)
        fresh_db.execute("UPDATE confirmation_attempt SET payload=?", (saved,))
        with self.assertRaisesRegex(ValueError, "CONSUMED_PIN_MISMATCH"):
            self.confirm("CONFIRMED")
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_unverified_consumption_cannot_reach_transport(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        with self.assertRaisesRegex(ValueError, "CONSUMED_PIN_MISMATCH"):
            confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=self, expected_phase="PENDING",
                consume_confirmation_attempt=lambda plan: True,
                hold_consumed_attempt=self.attempt_journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == self.identity and path == self.path.resolve())
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(self.phase, "PENDING")
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)

    def test_journal_writer_reservation_spans_confirmation_and_recovery(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        competitor = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(competitor.close)
        original_confirm = self.confirm_migration
        original_read = self.read_migration_status
        blocked = []

        def competing_write(label):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                competitor.execute("BEGIN IMMEDIATE")
            blocked.append(label)

        def confirm(plan, challenge):
            competing_write("CAS")
            return original_confirm(plan, challenge)

        def read(plan, challenge):
            # Initial status observation is deliberately outside the journal
            # reservation; the second observation is inside it.
            if self.phase == "CONFIRMED" and self.attempt_journal._db.in_transaction:
                competing_write("status")
            return original_read(plan, challenge)

        self.confirm_migration = confirm
        self.read_migration_status = read
        self.assertEqual(self.confirm(), "CONFIRMED_SUCCESSOR")
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(blocked, ["CAS", "status", "status"])
        self.assertEqual(self.confirm_calls, 1)
        competitor.execute("BEGIN IMMEDIATE")
        competitor.rollback()
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)


    def test_nonzero_journal_busy_timeout_after_consumption_refuses_cas(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        journal = self.attempt_journal

        def consume_then_change_wait(plan):
            result = journal.consume(plan)
            # No competing lock is needed to reproduce this unsafe policy.
            # The caller must not be able to introduce a long SQLite wait
            # while the financial writer reservation is held.
            journal._db.execute("PRAGMA busy_timeout=60000")
            return result

        with self.assertRaisesRegex(ValueError, "MIGRATION_AUTHORITY_BUSY_TIMEOUT"):
            confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan,
                predecessor_schema=self.v1, successor_schema=self.v2,
                transport=self, expected_phase="PENDING",
                consume_confirmation_attempt=consume_then_change_wait,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path:
                    identity == self.identity and path == self.path.resolve())
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(self.phase, "PENDING")
        self.assertFalse(journal._db.in_transaction)
        self.assertEqual(journal._db.execute("PRAGMA busy_timeout").fetchone(), (60000,))
        journal._db.execute("PRAGMA busy_timeout=0")
        self.assertTrue(journal.verify_consumed(self.plan))
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_CONSUMED"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_journal_contention_after_consumption_never_replays_cas(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        rival = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(rival.close)

        def consume_then_contend(plan):
            result = self.attempt_journal.consume(plan)
            rival.execute("BEGIN IMMEDIATE")
            return result

        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                confirm_guarded_migration_offline(
                    self.path, pinned_plan=self.plan,
                    predecessor_schema=self.v1, successor_schema=self.v2,
                    transport=self, expected_phase="PENDING",
                    consume_confirmation_attempt=consume_then_contend,
                    hold_consumed_attempt=self.attempt_journal.hold_consumed,
                    verify_proof=lambda identity, message, proof: message == proof,
                    verify_file_enrollment=lambda identity, path:
                        identity == self.identity and path == self.path.resolve())
        finally:
            rival.rollback()
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(self.phase, "PENDING")
        self.assertTrue(self.attempt_journal.verify_consumed(self.plan))
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_CONSUMED"):
            self.confirm()
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()

    def test_callback_busy_timeout_mutation_refuses_confirmation_and_recovery(self):
        self.stage()
        self.db.commit()
        before = tuple(self.db.iterdump())
        journal = self.attempt_journal
        authority_db = sqlite3.connect(
            self.path.with_name("callback-authority.sqlite"),
            isolation_level=None, timeout=0)
        self.addCleanup(authority_db.close)
        authority = OfflineMigrationAuthority(authority_db)
        authority.enroll(self.plan)
        authority.advance(self.plan, expected_phase="READY")
        original_confirm = self.confirm_migration
        original_read = self.read_migration_status
        changes = []

        def change_wait(label):
            self.assertTrue(journal._db.in_transaction)
            journal._db.execute("PRAGMA busy_timeout=60000")
            changes.append(label)

        def confirm_and_change(plan, challenge):
            reply = original_confirm(plan, challenge)
            authority.advance(plan, expected_phase="PENDING")
            change_wait("CAS")
            return reply

        def read_authority(plan, challenge):
            authority.verify(plan, expected_phase=self.phase)
            return original_read(plan, challenge)

        self.confirm_migration = confirm_and_change
        self.read_migration_status = read_authority
        # The independent CAS may already be durable; refusing the adapter
        # result must not imply that the authority write rolled back.
        with self.assertRaisesRegex(ValueError, "MIGRATION_AUTHORITY_BUSY_TIMEOUT"):
            self.confirm()
        self.assertEqual(changes, ["CAS"])
        self.assertEqual(self.confirm_calls, 1)
        self.assertFalse(journal._db.in_transaction)
        self.assertEqual(journal._db.execute("PRAGMA busy_timeout").fetchone(), (60000,))
        authority.verify(self.plan, expected_phase="CONFIRMED")
        journal._db.execute("PRAGMA busy_timeout=0")
        self.assertTrue(journal.verify_consumed(self.plan))

        def read_and_change(plan, challenge):
            if journal._db.in_transaction:
                change_wait("held status")
            return read_authority(plan, challenge)

        self.read_migration_status = read_and_change
        with self.assertRaisesRegex(ValueError, "MIGRATION_AUTHORITY_BUSY_TIMEOUT"):
            self.confirm("CONFIRMED")
        self.assertEqual(changes, ["CAS", "held status"])
        self.assertFalse(journal._db.in_transaction)
        self.assertEqual(journal._db.execute("PRAGMA busy_timeout").fetchone(), (60000,))

        # Reopen the journal without resetting the durable consumed claim.
        journal._db.execute("PRAGMA busy_timeout=0")
        fresh = sqlite3.connect(self.attempt_path, isolation_level=None, timeout=0)
        self.addCleanup(fresh.close)
        self.attempt_journal = OfflineConfirmationAttemptJournal(fresh)
        self.assertTrue(self.attempt_journal.verify_consumed(self.plan))
        self.read_migration_status = read_authority
        self.assertEqual(self.confirm("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        with self.assertRaisesRegex(ValueError, "PHASE_MISMATCH"):
            self.confirm("PENDING")
        self.assertEqual(self.confirm_calls, 1)
        authority.verify(self.plan, expected_phase="CONFIRMED")
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()


    def test_owned_journal_composes_without_exposing_connection(self):
        self.stage()
        self.db.commit()
        original = tuple(self.db.iterdump())
        journal = OwnedOfflineConfirmationJournal(
            self.attempt_path, pinned_plan=self.plan,
            pinned_file_identity=(self.attempt_path.stat().st_dev,
                                  self.attempt_path.stat().st_ino),
            consume_independent_attempt=self.independent_attempt.consume,
            verify_independent_attempt=self.independent_attempt.verify_consumed,
            verify_journal_enrollment=lambda plan, path:
                plan == self.plan and path == self.attempt_path.resolve())

        def run(phase):
            return confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=self, expected_phase=phase,
                consume_confirmation_attempt=journal.consume,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path: path == self.path.resolve())

        self.assertEqual(run("PENDING"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(run("CONFIRMED"), "CONFIRMED_SUCCESSOR")
        self.assertEqual(self.confirm_calls, 1)
        self.assertTrue(self.attempt_journal.verify_consumed(self.plan))
        self.assertEqual(tuple(self.db.iterdump()), original)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)

    def test_owned_journal_refuses_identical_replacement_between_callbacks(self):
        self.stage()
        self.db.commit()
        original = tuple(self.db.iterdump())
        journal = OwnedOfflineConfirmationJournal(
            self.attempt_path, pinned_plan=self.plan,
            pinned_file_identity=(self.attempt_path.stat().st_dev,
                                  self.attempt_path.stat().st_ino),
            consume_independent_attempt=self.independent_attempt.consume,
            verify_independent_attempt=self.independent_attempt.verify_consumed,
            verify_journal_enrollment=lambda plan, path: True)
        retained = self.attempt_path.with_name("retained-attempt.sqlite")
        replacement = self.attempt_path.with_name("replacement-attempt.sqlite")

        def consume_then_replace(plan):
            result = journal.consume(plan)
            shutil.copyfile(self.attempt_path, replacement)
            os.replace(self.attempt_path, retained)
            os.replace(replacement, self.attempt_path)
            return result

        with self.assertRaisesRegex(ValueError, "MIGRATION_ATTEMPT_FILE_IDENTITY"):
            confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=self, expected_phase="PENDING",
                consume_confirmation_attempt=consume_then_replace,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path: path == self.path.resolve())
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), original)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
        db = sqlite3.connect(retained, isolation_level=None, timeout=0)
        try:
            self.assertTrue(OfflineConfirmationAttemptJournal(db).verify_consumed(self.plan))
        finally:
            db.close()


    def test_owned_journal_restart_requires_retained_file_identity(self):
        self.stage()
        self.db.commit()
        original = tuple(self.db.iterdump())
        info = self.attempt_path.stat()
        pin = (info.st_dev, info.st_ino)

        def reopen(identity=pin):
            return OwnedOfflineConfirmationJournal(
                self.attempt_path, pinned_plan=self.plan,
                pinned_file_identity=identity,
                consume_independent_attempt=self.independent_attempt.consume,
                verify_independent_attempt=self.independent_attempt.verify_consumed,
                verify_journal_enrollment=lambda plan, path:
                    plan == self.plan and path == self.attempt_path.resolve())

        self.assertTrue(reopen().consume(self.plan))
        with reopen().hold_consumed(self.plan) as held:
            self.assertIs(held, True)
        for malformed in (None, [], (True, pin[1]), (pin[0], -1)):
            with self.subTest(pin=malformed):
                with self.assertRaisesRegex(ValueError, "MIGRATION_ATTEMPT_FILE_IDENTITY"):
                    reopen(malformed)

        retained = self.attempt_path.with_name("restart-retained.sqlite")
        replacement = self.attempt_path.with_name("restart-replacement.sqlite")
        shutil.copyfile(self.attempt_path, replacement)
        os.replace(self.attempt_path, retained)
        os.replace(replacement, self.attempt_path)
        # A fresh owner with a pathname-only enrollment callback must not
        # silently adopt the replacement inode as its initial identity.
        with self.assertRaisesRegex(ValueError, "MIGRATION_ATTEMPT_FILE_IDENTITY"):
            reopen()
        os.replace(retained, self.attempt_path)
        with reopen().hold_consumed(self.plan) as held:
            self.assertIs(held, True)
        self.assertEqual(self.confirm_calls, 0)
        self.assertEqual(tuple(self.db.iterdump()), original)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)


    def test_owned_journal_in_place_restore_cannot_repeat_independent_claim(self):
        self.stage()
        self.db.commit()
        original = tuple(self.db.iterdump())
        info = self.attempt_path.stat()
        pin = (info.st_dev, info.st_ino)
        saved = self.attempt_journal._db.execute(
            "SELECT payload FROM confirmation_attempt").fetchone()[0]

        def reopen():
            return OwnedOfflineConfirmationJournal(
                self.attempt_path, pinned_plan=self.plan,
                pinned_file_identity=pin,
                consume_independent_attempt=self.independent_attempt.consume,
                verify_independent_attempt=self.independent_attempt.verify_consumed,
                verify_journal_enrollment=lambda plan, path:
                    plan == self.plan and path == self.attempt_path.resolve())

        def run(journal):
            return confirm_guarded_migration_offline(
                self.path, pinned_plan=self.plan, predecessor_schema=self.v1,
                successor_schema=self.v2, transport=self, expected_phase="PENDING",
                consume_confirmation_attempt=journal.consume,
                hold_consumed_attempt=journal.hold_consumed,
                verify_proof=lambda identity, message, proof: message == proof,
                verify_file_enrollment=lambda identity, path: path == self.path.resolve())

        self.stale_status = True
        with self.assertRaisesRegex(ValueError, "UNRESOLVED"):
            run(reopen())
        self.assertEqual(self.confirm_calls, 1)
        # Restore just the local claim, retaining inode.
        self.attempt_journal._db.execute(
            "UPDATE confirmation_attempt SET payload=?", (saved,))
        info = self.attempt_path.stat()
        self.assertEqual((info.st_dev, info.st_ino), pin)
        with self.assertRaisesRegex(ValueError, "ATTEMPT_ALREADY_CONSUMED"):
            run(reopen())
        self.assertEqual(self.confirm_calls, 1)
        self.assertTrue(self.independent_attempt.verify_consumed(self.plan))
        self.assertEqual(tuple(self.db.iterdump()), original)
        self.assertTrue(SessionEquityCheckpoint(self.db).snapshot().halted)
