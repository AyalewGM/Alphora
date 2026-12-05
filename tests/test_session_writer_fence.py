"""Synthetic isolated P0 #42 journal tests; no runtime dispatch."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_writer_fence import JournalAnchor, SessionWriterFence

SESSION = "2026-11-27"
GENESIS = "a" * 64
WORK = "b" * 64
COMMAND = "c" * 64
SETTLEMENT = "d" * 64
TRANSITION = "e" * 64
OTHER = "f" * 64


class SessionWriterFenceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "fence.db"

    def connection(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=0)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def fence(self, db, session=SESSION):
        return SessionWriterFence(db, session_id=session, genesis_receipt=GENESIS)

    def test_missing_state_and_explicit_genesis(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_UNAVAILABLE"):
                fence.snapshot()
            self.assertFalse(db.in_transaction)
            initial = fence.bootstrap()
            self.assertEqual(initial.revision, 1)
            self.assertEqual(initial.pending, ())
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ALREADY_EXISTS"):
                fence.bootstrap()
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CORRUPT"):
                self.fence(db, "2026-11-30").snapshot()
            self.assertEqual(fence.snapshot(), initial)

    def test_unresolved_claim_survives_restart_and_prevents_freeze(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            initial = fence.bootstrap()
            admitted = fence.claim(WORK, COMMAND, expected_revision=initial.revision)
            self.assertEqual(admitted.pending, (WORK,))
        with closing(self.connection()) as db:
            fence = self.fence(db)
            self.assertEqual(fence.snapshot(), admitted)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_UNRESOLVED_WORK"):
                fence.freeze(TRANSITION, expected_revision=admitted.revision)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_WORK_REQUIRES_RECOVERY"):
                fence.claim(WORK, COMMAND, expected_revision=admitted.revision)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_UNKNOWN_WORK"):
                fence.complete(OTHER, SETTLEMENT)
            self.assertEqual(fence.snapshot(), admitted)
            completed = fence.complete(WORK, SETTLEMENT)
            self.assertEqual(completed.pending, ())
            self.assertEqual(fence.complete(WORK, SETTLEMENT), completed)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CONFLICTING_COMPLETION"):
                fence.complete(WORK, OTHER)
            frozen = fence.freeze(TRANSITION, expected_revision=completed.revision)
            self.assertEqual(frozen.freeze_receipt, TRANSITION)
        with closing(self.connection()) as db:
            fence = self.fence(db)
            self.assertEqual(fence.snapshot(), frozen)
            self.assertEqual(fence.freeze(TRANSITION, expected_revision=completed.revision), frozen)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CONFLICTING_FREEZE"):
                fence.freeze(OTHER, expected_revision=completed.revision)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_FROZEN"):
                fence.claim(OTHER, COMMAND, expected_revision=frozen.revision)
            self.assertEqual(fence.complete(WORK, SETTLEMENT), frozen)
            self.assertEqual(fence.snapshot(), frozen)

    def test_stale_revision_after_offsetting_work_and_competing_writer(self):
        with closing(self.connection()) as first, closing(self.connection()) as second:
            a, b = self.fence(first), self.fence(second)
            initial = a.bootstrap()
            first.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    b.claim(WORK, COMMAND, expected_revision=initial.revision)
                with self.assertRaisesRegex(ValueError, "SESSION_FENCE_OUTER_TRANSACTION"):
                    a.claim(WORK, COMMAND, expected_revision=initial.revision)
            finally:
                first.rollback()
            self.assertEqual(b.snapshot(), initial)
            b.claim(WORK, COMMAND, expected_revision=initial.revision)
            complete = b.complete(WORK, SETTLEMENT)
            self.assertEqual(complete.pending, initial.pending)
            with self.assertRaisesRegex(ValueError, "STALE_SESSION_FENCE_REVISION"):
                a.freeze(TRANSITION, expected_revision=initial.revision)
            with self.assertRaisesRegex(ValueError, "STALE_SESSION_FENCE_REVISION"):
                a.claim(OTHER, COMMAND, expected_revision=initial.revision)
            frozen = a.freeze(TRANSITION, expected_revision=complete.revision)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_FROZEN"):
                b.claim(OTHER, COMMAND, expected_revision=frozen.revision)

    def test_corrupt_journal_cannot_admit_or_freeze(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            fence.bootstrap()
            state = fence.claim(WORK, COMMAND, expected_revision=1)
            # A freeze with unresolved work is not a valid journal history.
            db.execute("INSERT INTO session_writer_events VALUES(3, ?, 'FREEZE', NULL, ?)",
                       (SESSION, TRANSITION))
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CORRUPT"):
                fence.snapshot()
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CORRUPT"):
                fence.complete(WORK, SETTLEMENT)
            db.execute("DELETE FROM session_writer_events WHERE sequence=3")
            self.assertEqual(fence.snapshot(), state)
            db.execute("UPDATE session_writer_events SET sequence=4 WHERE sequence=2")
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_CORRUPT"):
                fence.claim(OTHER, COMMAND, expected_revision=state.revision)
            self.assertFalse(db.in_transaction)

    @unittest.skipUnless(hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"),
                         "explicit autocommit modes require Python 3.12+")
    def test_explicit_transaction_modes_commit_before_return_and_reject_outer(self):
        for mode in (sqlite3.LEGACY_TRANSACTION_CONTROL, True):
            with self.subTest(mode=mode):
                path = self.path.with_name(f"mode-{mode}.db")
                with closing(sqlite3.connect(path, isolation_level=None,
                                             autocommit=mode)) as db:
                    fence = self.fence(db)
                    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
                        other = self.fence(reader)
                        initial = fence.bootstrap()
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(other.snapshot(), initial)
                        admitted = fence.claim(WORK, COMMAND, expected_revision=1)
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(other.snapshot(), admitted)
                        completed = fence.complete(WORK, SETTLEMENT)
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(other.snapshot(), completed)
                        frozen = fence.freeze(TRANSITION, expected_revision=3)
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(other.snapshot(), frozen)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(self.fence(db).snapshot(), frozen)
                with closing(sqlite3.connect(path, autocommit=False)) as db:
                    with self.assertRaisesRegex(ValueError, "SESSION_FENCE_.*TRANSACTION"):
                        self.fence(db).snapshot()
                    self.assertTrue(db.in_transaction)

    @unittest.skipUnless(hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"),
                         "explicit autocommit modes require Python 3.12+")
    def test_commit_failure_rolls_back_claim_in_both_supported_modes(self):
        for mode in (sqlite3.LEGACY_TRANSACTION_CONTROL, True):
            with self.subTest(mode=mode):
                path = self.path.with_name(f"rollback-{mode}.db")
                with closing(sqlite3.connect(path, isolation_level=None,
                                             autocommit=mode)) as db:
                    fence = self.fence(db)
                    initial = fence.bootstrap()

                    def deny_commit(action, arg1, arg2, database, source):
                        if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK

                    db.set_authorizer(deny_commit)
                    try:
                        with self.assertRaises(sqlite3.DatabaseError):
                            fence.claim(WORK, COMMAND, expected_revision=1)
                        self.assertFalse(db.in_transaction)
                    finally:
                        db.set_authorizer(None)
                    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
                        self.assertEqual(self.fence(reader).snapshot(), initial)
                    self.assertEqual(fence.snapshot(), initial)
                    admitted = fence.claim(WORK, COMMAND, expected_revision=1)
                with closing(sqlite3.connect(path, isolation_level=None)) as reader:
                    self.assertEqual(self.fence(reader).snapshot(), admitted)

    def test_drifted_trigger_cannot_silently_admit_or_mutate_work(self):
        for action, trigger_sql in (
            ("ignore", "BEFORE INSERT ON session_writer_events "
             "WHEN NEW.action='CLAIM' BEGIN SELECT RAISE(IGNORE); END"),
            ("mutate", "AFTER INSERT ON session_writer_events "
             "WHEN NEW.action='CLAIM' BEGIN UPDATE session_writer_events "
             "SET receipt='" + OTHER + "' WHERE sequence=NEW.sequence; END"),
        ):
            with self.subTest(action=action):
                path = self.path.with_name(action + ".db")
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    fence = self.fence(db)
                    initial = fence.bootstrap()
                    db.execute("CREATE TRIGGER drift " + trigger_sql)
                    with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                        fence.claim(WORK, COMMAND, expected_revision=1)
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM session_writer_events"
                    ).fetchone(), (1,))
                    db.execute("DROP TRIGGER drift")
                    self.assertEqual(fence.snapshot(), initial)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    self.assertEqual(self.fence(db).snapshot(), initial)

    def test_unsafe_durability_or_temp_shadow_rejected(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            initial = fence.bootstrap()
            db.execute("PRAGMA synchronous=OFF")
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                fence.claim(WORK, COMMAND, expected_revision=1)
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA journal_mode=MEMORY")
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                fence.claim(WORK, COMMAND, expected_revision=1)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TEMP TABLE session_writer_events AS "
                       "SELECT * FROM main.session_writer_events")
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                fence.claim(WORK, COMMAND, expected_revision=1)
            db.execute("DROP TABLE temp.session_writer_events")
            self.assertEqual(fence.snapshot(), initial)
            self.assertFalse(db.in_transaction)
        with closing(self.connection()) as db:
            self.assertEqual(self.fence(db).snapshot(), initial)

    def test_append_postcondition_even_without_schema_drift(self):
        class SuppressInsert(sqlite3.Connection):
            suppress = False

            def execute(self, sql, parameters=()):
                if self.suppress and sql.startswith(
                    "INSERT INTO session_writer_events VALUES(?,"
                ):
                    # Simulate a successful SQL statement with no journal effect.
                    return super().execute("SELECT 1 WHERE 0")
                return super().execute(sql, parameters)

        with closing(sqlite3.connect(self.path, isolation_level=None,
                                     factory=SuppressInsert)) as db:
            fence = self.fence(db)
            initial = fence.bootstrap()
            db.suppress = True
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                fence.claim(WORK, COMMAND, expected_revision=1)
            db.suppress = False
            self.assertEqual(fence.snapshot(), initial)
            self.assertFalse(db.in_transaction)


    def test_external_anchor_detects_valid_history_truncation_and_rewrite(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            fence.bootstrap()
            fence.claim(WORK, COMMAND, expected_revision=1)
            completed = fence.complete(WORK, SETTLEMENT)
            frozen = fence.freeze(TRANSITION, expected_revision=completed.revision)
            expected = fence.candidate_anchor()
            self.assertEqual(fence.verify_anchored_snapshot(expected), frozen)
            self.assertEqual(expected.revision, 4)
        with closing(self.connection()) as db:
            fence = self.fence(db)
            self.assertEqual(fence.candidate_anchor(), expected)
            self.assertEqual(fence.verify_anchored_snapshot(expected), frozen)
            # A changed completion receipt preserves derived state and revision.
            db.execute("UPDATE session_writer_events SET receipt=? WHERE sequence=3",
                       (OTHER,))
            self.assertEqual(fence.snapshot(), frozen)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                fence.verify_anchored_snapshot(expected)
            self.assertFalse(db.in_transaction)
            db.execute("UPDATE session_writer_events SET receipt=? WHERE sequence=3",
                       (SETTLEMENT,))
            self.assertEqual(fence.verify_anchored_snapshot(expected), frozen)
            # A valid earlier prefix removes a durable freeze. It must not
            # compare equal to the independently retained latest anchor.
            db.execute("DELETE FROM session_writer_events WHERE sequence=4")
            self.assertEqual(fence.snapshot(), completed)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                fence.verify_anchored_snapshot(expected)
            self.assertEqual(fence.snapshot(), completed)

    def test_external_anchor_validation_and_stale_revision(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            initial = fence.bootstrap()
            old = fence.candidate_anchor()
            self.assertIsInstance(old, JournalAnchor)
            self.assertEqual(fence.verify_anchored_snapshot(old), initial)
            for bad in (None, old.history_digest, replace(old, revision=True),
                        replace(old, revision=0), replace(old, history_digest="bad"),
                        replace(old, session_id="2026-11-30"),
                        replace(old, genesis_receipt=OTHER)):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                        fence.verify_anchored_snapshot(bad)
                    self.assertEqual(fence.snapshot(), initial)
            admitted = fence.claim(WORK, COMMAND, expected_revision=1)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                fence.verify_anchored_snapshot(old)
            current = fence.candidate_anchor()
            self.assertEqual(fence.verify_anchored_snapshot(current), admitted)
            self.assertNotEqual(current.history_digest, old.history_digest)
            self.assertFalse(db.in_transaction)

    def test_anchor_proposal_matches_exact_append_and_is_inert(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            initial = fence.bootstrap()
            anchor = fence.candidate_anchor()
            proposed = fence.propose_anchored_append(
                anchor, action="CLAIM", work_id=WORK, receipt=COMMAND)
            self.assertEqual(proposed.revision, 2)
            self.assertEqual(fence.snapshot(), initial)
            self.assertEqual(fence.candidate_anchor(), anchor)
            self.assertEqual(proposed, fence.propose_anchored_append(
                anchor, action="CLAIM", work_id=WORK, receipt=COMMAND))
            self.assertNotEqual(proposed, fence.propose_anchored_append(
                anchor, action="CLAIM", work_id=WORK, receipt=OTHER))
            fence.claim(WORK, COMMAND, expected_revision=1)
            self.assertEqual(fence.candidate_anchor(), proposed)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                fence.propose_anchored_append(
                    anchor, action="CLAIM", work_id=OTHER, receipt=COMMAND)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_WORK_REQUIRES_RECOVERY"):
                fence.propose_anchored_append(
                    proposed, action="CLAIM", work_id=WORK, receipt=COMMAND)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_UNRESOLVED_WORK"):
                fence.propose_anchored_append(
                    proposed, action="FREEZE", work_id=None, receipt=TRANSITION)
            completion = fence.propose_anchored_append(
                proposed, action="COMPLETE", work_id=WORK, receipt=SETTLEMENT)
            self.assertEqual(fence.candidate_anchor(), proposed)
            fence.complete(WORK, SETTLEMENT)
            self.assertEqual(fence.candidate_anchor(), completion)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_WORK_REQUIRES_RECOVERY"):
                fence.propose_anchored_append(
                    completion, action="COMPLETE", work_id=WORK, receipt=SETTLEMENT)
            freeze = fence.propose_anchored_append(
                completion, action="FREEZE", work_id=None, receipt=TRANSITION)
            self.assertEqual(fence.candidate_anchor(), completion)
            fence.freeze(TRANSITION, expected_revision=3)
            self.assertEqual(fence.candidate_anchor(), freeze)
        with closing(self.connection()) as db:
            fence = self.fence(db)
            self.assertEqual(fence.verify_anchored_snapshot(freeze).freeze_receipt,
                             TRANSITION)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_FROZEN"):
                fence.propose_anchored_append(
                    freeze, action="CLAIM", work_id=OTHER, receipt=COMMAND)

    def test_anchor_proposal_refuses_tampering_and_invalid_event(self):
        with closing(self.connection()) as db:
            fence = self.fence(db)
            fence.bootstrap()
            fence.claim(WORK, COMMAND, expected_revision=1)
            expected = fence.candidate_anchor()
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_UNKNOWN_WORK"):
                fence.propose_anchored_append(
                    expected, action="COMPLETE", work_id=OTHER, receipt=SETTLEMENT)
            for action, work_id in (("GENESIS", None), ("FREEZE", WORK),
                                    ("CLAIM", None), ("COMPLETE", None)):
                with self.subTest(action=action, work_id=work_id):
                    with self.assertRaises(ValueError):
                        fence.propose_anchored_append(
                            expected, action=action, work_id=work_id, receipt=OTHER)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_INVALID_ANCHOR"):
                fence.propose_anchored_append(
                    replace(expected, revision=True), action="COMPLETE",
                    work_id=WORK, receipt=SETTLEMENT)
            self.assertEqual(fence.candidate_anchor(), expected)
            db.execute("UPDATE session_writer_events SET receipt=? WHERE sequence=2",
                       (OTHER,))
            tampered = fence.candidate_anchor()
            self.assertEqual(tampered.revision, expected.revision)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                fence.propose_anchored_append(
                    expected, action="COMPLETE", work_id=WORK, receipt=SETTLEMENT)
            self.assertEqual(fence.candidate_anchor(), tampered)
            self.assertFalse(db.in_transaction)


    def test_pinned_append_and_exact_recovery_across_restart(self):
        events = (("CLAIM", WORK, COMMAND),
                  ("COMPLETE", WORK, SETTLEMENT),
                  ("FREEZE", None, TRANSITION))
        with closing(self.connection()) as db:
            fence = self.fence(db)
            fence.bootstrap()
            predecessor = fence.candidate_anchor()
        for action, work, receipt in events:
            with self.subTest(action=action):
                with closing(self.connection()) as db:
                    fence = self.fence(db)
                    successor = fence.propose_anchored_append(
                        predecessor, action=action, work_id=work, receipt=receipt)
                    self.assertEqual(fence.candidate_anchor(), predecessor)
                    self.assertEqual(fence.reconcile_anchored_append(
                        predecessor, successor, action=action, work_id=work,
                        receipt=receipt), successor)
                    self.assertFalse(db.in_transaction)
                with closing(self.connection()) as db:
                    fence = self.fence(db)
                    state = fence.verify_anchored_snapshot(successor)
                    self.assertEqual(fence.reconcile_anchored_append(
                        predecessor, successor, action=action, work_id=work,
                        receipt=receipt), successor)
                    self.assertEqual(fence.snapshot(), state)
                    for bad_predecessor, bad_receipt in (
                        (replace(predecessor, history_digest=OTHER), receipt),
                        (predecessor, OTHER),
                    ):
                        with self.assertRaisesRegex(
                                ValueError, "SESSION_FENCE_TRANSITION_MISMATCH"):
                            fence.reconcile_anchored_append(
                                bad_predecessor, successor, action=action,
                                work_id=work, receipt=bad_receipt)
                    self.assertEqual(fence.candidate_anchor(), successor)
                predecessor = successor
        with closing(self.connection()) as db:
            fence = self.fence(db)
            self.assertEqual(fence.snapshot().freeze_receipt, TRANSITION)
            self.assertEqual(fence.snapshot().revision, 4)
            self.assertEqual(fence.snapshot().pending, ())
            self.assertEqual(fence.candidate_anchor(), predecessor)

    def test_pinned_append_rejects_competing_intents_and_wrong_successor(self):
        with closing(self.connection()) as first, closing(self.connection()) as second:
            a, b = self.fence(first), self.fence(second)
            a.bootstrap()
            predecessor = a.candidate_anchor()
            winner = a.propose_anchored_append(
                predecessor, action="CLAIM", work_id=WORK, receipt=COMMAND)
            loser = b.propose_anchored_append(
                predecessor, action="CLAIM", work_id=OTHER, receipt=COMMAND)
            for invalid in (replace(winner, history_digest=OTHER),
                            replace(winner, revision=True),
                            replace(winner, session_id="2026-11-30")):
                with self.assertRaisesRegex(ValueError, "SESSION_FENCE_"):
                    a.reconcile_anchored_append(
                        predecessor, invalid, action="CLAIM", work_id=WORK,
                        receipt=COMMAND)
                self.assertEqual(a.candidate_anchor(), predecessor)
            first.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    b.reconcile_anchored_append(
                        predecessor, loser, action="CLAIM", work_id=OTHER,
                        receipt=COMMAND)
            finally:
                first.execute("ROLLBACK")
            self.assertEqual(a.reconcile_anchored_append(
                predecessor, winner, action="CLAIM", work_id=WORK,
                receipt=COMMAND), winner)
            with self.assertRaisesRegex(ValueError, "SESSION_FENCE_ANCHOR_MISMATCH"):
                b.reconcile_anchored_append(
                    predecessor, loser, action="CLAIM", work_id=OTHER,
                    receipt=COMMAND)
            self.assertEqual(b.snapshot().pending, (WORK,))
            self.assertEqual(b.candidate_anchor(), winner)
            self.assertFalse(second.in_transaction)
