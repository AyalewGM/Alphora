"""Offline SQLite CAS reference tests; not independent witness acceptance."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import sqlite3
import unittest
from unittest.mock import patch

from alphora.session_checkpoint_retention_cas_reference import ReferenceRetentionCAS
from alphora.session_checkpoint_retention_transition import (
    RetentionEnrollment, bound_reservation, prepare_retention, seal_retention,
)
from test_session_checkpoint_terminal_seal_reference import (
    IDENTITY, WITNESS, ATTEMPT, CLAIM, SUCCESSOR, ABORTED, COMMITTED,
)


class RetentionCASReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "retention.sqlite"
        self.store = ReferenceRetentionCAS.provision_reference(
            self.path, pinned_identity=IDENTITY)
        self.enrollment = RetentionEnrollment(
            IDENTITY, WITNESS, "f" * 64, ATTEMPT, CLAIM)
        self.bound = bound_reservation(self.enrollment)
        self.prepared = prepare_retention(self.bound, self.bound, SUCCESSOR)

    def reopen(self):
        return ReferenceRetentionCAS(self.path, pinned_identity=IDENTITY)

    def test_lost_reply_cold_reopen_cannot_allocate_second_attempt(self):
        self.store.reserve_reference(self.enrollment)
        self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        reopened = self.reopen()
        self.assertEqual(reopened.reserve_reference(self.enrollment), self.prepared.canonical())
        for changed in (
            replace(self.enrollment, attempt="9" * 64),
            replace(self.enrollment, attempt="9" * 64, claim=replace(CLAIM, ticket="8" * 64)),
            replace(self.enrollment, claim=replace(CLAIM, expected_digest="8" * 64)),
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "ADMISSION_CONFLICT"):
                reopened.reserve_reference(changed)
        self.assertEqual(reopened.read(self.enrollment), self.prepared.canonical())

    def test_concurrent_duplicate_revision_has_one_winner(self):
        barrier = threading.Barrier(2)
        def enroll(candidate):
            handle = self.reopen()
            barrier.wait(timeout=5)
            try:
                handle.reserve_reference(candidate)
                return True
            except ValueError as exc:
                self.assertIn("ADMISSION_CONFLICT", str(exc))
                return False
        other = replace(self.enrollment, attempt="9" * 64)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(enroll, (self.enrollment, other)))
        self.assertEqual(sorted(results), [False, True])

    def test_terminal_cas_rejects_stale_writer_after_restart(self):
        self.store.reserve_reference(self.enrollment)
        self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        aborted = seal_retention(self.prepared, self.prepared, ABORTED)
        committed = seal_retention(self.prepared, self.prepared, COMMITTED)
        self.store.compare_and_swap(self.prepared, self.prepared, aborted)
        reopened = self.reopen()
        with self.assertRaisesRegex(ValueError, "CAS_STALE"):
            reopened.compare_and_swap(self.prepared, self.prepared, committed)
        self.assertEqual(reopened.read(self.enrollment), aborted.canonical())
        self.assertEqual(reopened.reserve_reference(self.enrollment), aborted.canonical())

    def test_missing_and_generation_mismatch_never_initialize(self):
        with self.assertRaisesRegex(ValueError, "ADMISSION_MISSING"):
            self.store.read(self.enrollment)
        with self.assertRaisesRegex(ValueError, "ADMISSION_MISSING"):
            self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        with self.assertRaisesRegex(ValueError, "NAMESPACE"):
            ReferenceRetentionCAS(self.path, pinned_identity=replace(IDENTITY, generation=2))
        with self.assertRaises(FileExistsError):
            ReferenceRetentionCAS.provision_reference(self.path, pinned_identity=IDENTITY)
        missing = self.path.with_name("missing.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            ReferenceRetentionCAS(missing, pinned_identity=IDENTITY)
        self.assertFalse(missing.exists())

    def execute_ddl(self, sql):
        with sqlite3.connect(self.path) as db:
            db.execute(sql)

    def test_schema_drift_rejected_on_existing_handle_and_reopen(self):
        self.store.reserve_reference(self.enrollment)
        self.execute_ddl("CREATE TRIGGER undo_update AFTER UPDATE ON retained "
                         "BEGIN UPDATE retained SET state=OLD.state WHERE revision=NEW.revision; END")
        for action in (self.reopen, lambda: self.store.read(self.enrollment),
                       lambda: self.store.reserve_reference(self.enrollment),
                       lambda: self.store.compare_and_swap(self.bound, self.bound, self.prepared)):
            with self.assertRaisesRegex(ValueError, "RETENTION_SCHEMA"):
                action()
        self.execute_ddl("DROP TRIGGER undo_update")
        self.assertEqual(self.reopen().read(self.enrollment), self.bound.canonical())
        self.execute_ddl("ALTER TABLE retained ADD COLUMN unexpected TEXT")
        with self.assertRaisesRegex(ValueError, "RETENTION_SCHEMA"):
            self.reopen()

    def test_namespace_tampering_rejected_on_existing_handle(self):
        self.store.reserve_reference(self.enrollment)
        self.execute_ddl("UPDATE namespace SET pin=X'00'")
        with self.assertRaisesRegex(ValueError, "RETENTION_NAMESPACE"):
            self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        with self.assertRaisesRegex(ValueError, "RETENTION_NAMESPACE"):
            self.reopen()

    def test_postconditions_reject_reverted_insert_and_update(self):
        # Deliberately bypass only schema checking to exercise the second
        # line of defense; not an accepted operational configuration.
        self.execute_ddl("CREATE TRIGGER undo_insert AFTER INSERT ON retained "
                         "BEGIN UPDATE retained SET state=X'00' WHERE revision=NEW.revision; END")
        with patch.object(ReferenceRetentionCAS, "_verify_schema", return_value=None):
            with self.assertRaisesRegex(ValueError, "RETENTION_POSTCONDITION"):
                self.store.reserve_reference(self.enrollment)
        self.execute_ddl("DROP TRIGGER undo_insert")
        with self.assertRaisesRegex(ValueError, "ADMISSION_MISSING"):
            self.store.read(self.enrollment)
        self.store.reserve_reference(self.enrollment)
        self.store.compare_and_swap(self.bound, self.bound, self.prepared)
        aborted = seal_retention(self.prepared, self.prepared, ABORTED)
        self.execute_ddl("CREATE TRIGGER undo_update AFTER UPDATE ON retained "
                         "BEGIN UPDATE retained SET state=OLD.state WHERE revision=NEW.revision; END")
        with patch.object(ReferenceRetentionCAS, "_verify_schema", return_value=None):
            with self.assertRaisesRegex(ValueError, "RETENTION_POSTCONDITION"):
                self.store.compare_and_swap(self.prepared, self.prepared, aborted)
        self.execute_ddl("DROP TRIGGER undo_update")
        self.assertEqual(self.reopen().read(self.enrollment), self.prepared.canonical())


if __name__ == "__main__":
    unittest.main()
