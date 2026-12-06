"""Synthetic checkpoint fingerprint tests; no runtime authority."""
import sqlite3
import tempfile
from pathlib import Path
import unittest
from decimal import Decimal as D

from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_equity_history import (
    equity_epoch_snapshot, equity_history_digest,
    revalidate_equity_epoch_in_transaction, commit_session_loss_observation,
)


class EquityHistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.store = SessionEquityCheckpoint(self.db)
        self.store.bootstrap("2026-11-02", D("100000"), "a"*64,
                             proven_new_book=True)

    def digest(self, db=None, **overrides):
        context = dict(authority_id="b"*64, account_digest="c"*64, generation=1)
        context.update(overrides)
        return equity_history_digest(self.db if db is None else db, **context)

    def mark(self, amount, receipt):
        old = self.store.snapshot()
        return self.store.observe(session_id=old.session_id, equity=D(amount),
                                  receipt=receipt*64, expected_revision=old.revision,
                                  reconciled=True, marks_verified=True)

    def test_loss_halt_and_recovered_mark_bind_history(self):
        self.mark("105000", "d")
        self.store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt="e"*64,
                            expected_revision=1, reconciled=True, zero_pending=True,
                            verified_calendar=True)
        self.assertFalse(self.mark("102900.01", "1").halted)
        before = self.digest()
        copy = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(copy.close)
        self.db.backup(copy)
        self.assertEqual(before, self.digest(copy))
        self.assertTrue(self.mark("102900.00", "2").halted)
        self.assertTrue(self.mark("105000", "3").halted)
        retained = self.digest()
        self.assertNotEqual(before, retained)
        self.assertNotEqual(self.digest(copy), retained)
        self.assertFalse(SessionEquityCheckpoint(copy).snapshot().halted)
        # Exact historical replay does not alter retained evidence.
        self.mark("102900.00", "2")
        self.assertEqual(retained, self.digest())

    def test_manual_halt_and_identity_binding(self):
        before = self.digest()
        self.store.halt()
        halted = self.digest()
        self.assertNotEqual(before, halted)
        self.store.halt()
        self.assertEqual(halted, self.digest())
        for context in (dict(generation=2), dict(account_digest="d"*64),
                        dict(authority_id="e"*64)):
            self.assertNotEqual(halted, self.digest(**context))
        with self.assertRaises(ValueError):
            self.digest(generation=True)

    def test_corruption_and_schema_shadow_fail_closed(self):
        self.store.halt()
        self.db.execute("CREATE TEMP TABLE session_equity_checkpoint(id INTEGER)")
        with self.assertRaisesRegex(ValueError, "EQUITY_HISTORY_SCHEMA"):
            self.digest()
        self.db.execute("DROP TABLE temp.session_equity_checkpoint")
        self.db.execute("DROP TRIGGER session_equity_halts_no_delete")
        with self.assertRaisesRegex(ValueError, "EQUITY_HISTORY_SCHEMA"):
            self.digest()
        self.db.execute("DELETE FROM session_equity_halt_events")
        self.db.execute("""CREATE TRIGGER session_equity_halts_no_delete
                BEFORE DELETE ON session_equity_halt_events
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_HALT'); END""")
        with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
            self.digest()

    def test_outer_transaction_digest_is_tentative(self):
        before = self.digest()
        self.db.execute("BEGIN IMMEDIATE")
        self.store.halt()
        self.assertNotEqual(before, self.digest())
        self.assertTrue(self.db.in_transaction)
        self.db.execute("ROLLBACK")
        self.assertEqual(before, self.digest())
        self.assertFalse(self.store.snapshot().halted)

    def epoch(self, db=None, **overrides):
        context = dict(authority_id="b"*64, account_digest="c"*64, generation=1)
        context.update(overrides)
        return equity_epoch_snapshot(self.db if db is None else db, **context)

    def test_epoch_changes_only_at_opening_not_marks_or_halt(self):
        initial = self.epoch()
        self.assertEqual(initial.opening_revision, 0)
        self.mark("105000", "d")
        closing = self.epoch()
        self.assertEqual(initial.epoch_digest, closing.epoch_digest)
        self.assertNotEqual(initial.history_digest, closing.history_digest)
        args = dict(previous_session="2026-11-02", next_session="2026-11-03",
                    opening_equity=D("105000"), opening_receipt="e"*64,
                    expected_revision=1, reconciled=True, zero_pending=True,
                    verified_calendar=True)
        self.store.rollover(**args)
        opened = self.epoch()
        self.assertNotEqual(closing.epoch_digest, opened.epoch_digest)
        self.assertEqual(opened.opening_revision, 2)
        self.assertEqual(opened.state.opening_equity, D("105000"))
        self.assertEqual(opened.history_digest, self.digest())
        self.assertFalse(self.mark("102900.01", "1").halted)
        self.assertTrue(self.mark("102900.00", "2").halted)
        self.assertTrue(self.mark("105000", "3").halted)
        self.store.rollover(**args)  # historical retry cannot clear halt
        later = self.epoch()
        self.assertEqual(opened.epoch_digest, later.epoch_digest)
        self.assertEqual(later.opening_revision, 2)
        self.assertTrue(later.state.halted)
        self.assertGreater(later.state.revision, later.opening_revision)
        self.assertNotEqual(opened.history_digest, later.history_digest)
        copy = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(copy.close)
        self.db.backup(copy)
        self.assertEqual(later, self.epoch(copy))
        self.assertNotEqual(later.epoch_digest, self.epoch(generation=2).epoch_digest)

    def test_epoch_tentative_rollover_and_schema_refusal(self):
        self.mark("105000", "d")
        before = self.epoch()
        self.db.execute("BEGIN IMMEDIATE")
        self.store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt="e"*64,
                            expected_revision=1, reconciled=True, zero_pending=True,
                            verified_calendar=True)
        self.assertNotEqual(before.epoch_digest, self.epoch().epoch_digest)
        self.assertTrue(self.db.in_transaction)
        self.db.execute("ROLLBACK")
        self.assertEqual(before, self.epoch())
        self.db.execute("CREATE TEMP TABLE session_equity_rollovers(revision INTEGER)")
        with self.assertRaisesRegex(ValueError, "EQUITY_HISTORY_SCHEMA"):
            self.epoch()


    def test_epoch_revalidation_rejects_same_epoch_stale_marks_and_halt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "equity.sqlite"
            writer = sqlite3.connect(path, isolation_level=None, timeout=0)
            other = sqlite3.connect(path, isolation_level=None, timeout=0)
            try:
                store = SessionEquityCheckpoint(writer)
                competing = SessionEquityCheckpoint(other)
                store.bootstrap("2026-11-02", D("100000"), "a"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="d"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                store.rollover(previous_session="2026-11-02",
                               next_session="2026-11-03",
                               opening_equity=D("105000"), opening_receipt="e"*64,
                               expected_revision=1, reconciled=True,
                               zero_pending=True, verified_calendar=True)
                identity = dict(authority_id="b"*64, account_digest="c"*64,
                                generation=1)
                prior = equity_epoch_snapshot(writer, **identity)
                with self.assertRaisesRegex(ValueError, "OWNER_TRANSACTION_REQUIRED"):
                    revalidate_equity_epoch_in_transaction(writer, prior, **identity)
                for amount, receipt, halted in (
                        ("102900.01", "1", False),
                        ("102900.00", "2", True),
                        ("105000.00", "3", True)):
                    competing.observe(session_id="2026-11-03", equity=D(amount),
                                      receipt=receipt*64,
                                      expected_revision=prior.state.revision,
                                      reconciled=True, marks_verified=True)
                    writer.execute("BEGIN IMMEDIATE")
                    try:
                        current = equity_epoch_snapshot(writer, **identity)
                        self.assertEqual(current.epoch_digest, prior.epoch_digest)
                        self.assertIs(current.state.halted, halted)
                        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
                            revalidate_equity_epoch_in_transaction(writer, prior, **identity)
                        self.assertEqual(
                            revalidate_equity_epoch_in_transaction(writer, current, **identity),
                            current)
                        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
                            revalidate_equity_epoch_in_transaction(
                                writer, current, **dict(identity, generation=2))
                        # Actual BEGIN IMMEDIATE, not the helper, excludes
                        # a competing writer until the outer transaction ends.
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            other.execute("BEGIN IMMEDIATE")
                        self.assertTrue(writer.in_transaction)
                    finally:
                        writer.execute("ROLLBACK")
                    prior = current
                self.assertTrue(equity_epoch_snapshot(other, **identity).state.halted)
            finally:
                writer.close()
                other.close()

    def test_sibling_write_requires_owner_rollback(self):
        """Actual checkpoint seam, synthetic sibling, NOT the operational OMS owner.

        A later component can corrupt a checkpoint after its own postcondition
        passes. The final comparison detects this; only the outer owner can
        ensure the whole transaction aborts, including unrelated writes.
        """
        identity = dict(authority_id="b"*64, account_digest="c"*64, generation=1)
        for unsafe_commit in (False, True):
            with self.subTest(unsafe_commit=unsafe_commit):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "shared.sqlite"
                    db = sqlite3.connect(path, isolation_level=None)
                    try:
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute("PRAGMA synchronous=FULL")
                        store = SessionEquityCheckpoint(db)
                        store.bootstrap("2026-11-02", D("100000"), "a"*64,
                                        proven_new_book=True)
                        store.observe(session_id="2026-11-02", equity=D("101000"),
                                      receipt="d"*64, expected_revision=0,
                                      reconciled=True, marks_verified=True)
                        store.observe(session_id="2026-11-02", equity=D("105000"),
                                      receipt="e"*64, expected_revision=1,
                                      reconciled=True, marks_verified=True)
                        # Privileged fault fixture: retain the trigger name but
                        # replace its body BEFORE capturing the baseline. This
                        # is not a claim that a normal writer can alter schema.
                        db.execute("DROP TRIGGER session_equity_marks_no_update")
                        db.execute("""CREATE TRIGGER session_equity_marks_no_update
                            BEFORE UPDATE ON session_equity_marks BEGIN SELECT 1; END""")
                        db.execute("CREATE TABLE sibling_receipt(id INTEGER PRIMARY KEY)")
                        db.execute("""CREATE TRIGGER injected_sibling_fault
                            AFTER INSERT ON sibling_receipt BEGIN
                              UPDATE session_equity_marks SET equity='101001'
                              WHERE session_id='2026-11-02' AND observation_number=1;
                            END""")
                        before = equity_epoch_snapshot(db, **identity)
                        args = dict(previous_session="2026-11-02",
                                    next_session="2026-11-03",
                                    opening_equity=D("105000"), opening_receipt="f"*64,
                                    expected_revision=before.state.revision,
                                    reconciled=True, zero_pending=True, verified_calendar=True)
                        db.execute("BEGIN IMMEDIATE")
                        store.rollover(**args)
                        tentative = equity_epoch_snapshot(db, **identity)
                        self.assertEqual(revalidate_equity_epoch_in_transaction(
                            db, tentative, **identity), tentative)
                        db.execute("INSERT INTO sibling_receipt VALUES(1)")
                        altered = equity_epoch_snapshot(db, **identity)
                        self.assertEqual(altered.state, tentative.state)
                        self.assertEqual(altered.epoch_digest, tentative.epoch_digest)
                        self.assertNotEqual(altered.history_digest, tentative.history_digest)
                        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
                            revalidate_equity_epoch_in_transaction(db, tentative, **identity)
                        # The inert read helper does not own the outer write.
                        # Deliberately demonstrate the unsafe catch-and-commit
                        # control, separately from the required rollback path.
                        self.assertTrue(db.in_transaction)
                        db.execute("COMMIT" if unsafe_commit else "ROLLBACK")
                    finally:
                        db.close()
                    db = sqlite3.connect(path, isolation_level=None)
                    try:
                        reopened = equity_epoch_snapshot(db, **identity)
                        receipts = db.execute("SELECT id FROM sibling_receipt").fetchall()
                        if unsafe_commit:
                            self.assertEqual(reopened, altered)
                            self.assertEqual(receipts, [(1,)])
                            continue  # known misuse, never operational acceptance
                        self.assertEqual(reopened, before)
                        self.assertEqual(receipts, [])
                        # Remove the injected sibling fault and retry the entire
                        # original transition exactly once under the owner.
                        db.execute("DROP TRIGGER injected_sibling_fault")
                        store = SessionEquityCheckpoint(db)
                        db.execute("BEGIN IMMEDIATE")
                        store.rollover(**args)
                        valid = equity_epoch_snapshot(db, **identity)
                        db.execute("INSERT INTO sibling_receipt VALUES(1)")
                        self.assertEqual(revalidate_equity_epoch_in_transaction(
                            db, valid, **identity), valid)
                        db.execute("COMMIT")
                        self.assertEqual(store.rollover(**args), valid.state)
                        self.assertEqual(equity_epoch_snapshot(db, **identity), valid)
                        stopped = store.observe(
                            session_id="2026-11-03", equity=D("102900.00"),
                            receipt="1"*64, expected_revision=valid.state.revision,
                            reconciled=True, marks_verified=True)
                        self.assertTrue(stopped.halted)
                        self.assertTrue(store.rollover(**args).halted)
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM sibling_receipt").fetchone(), (1,))
                    finally:
                        db.close()


class CommittedLossObservationTests(unittest.TestCase):
    identity = dict(authority_id="b"*64, account_digest="c"*64, generation=1)

    def test_separate_commit_exact_boundaries_and_restart(self):
        for openings, above, boundary, lower in (
                (("105000",), "102900.01", "102900.00", "102000.00"),
                (("98500", "97050", "95600", "95000"),
                 "93100.01", "93100.00", "93099.99")):
            with self.subTest(opening=openings[-1]), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "checkpoint.sqlite"
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    db.execute("PRAGMA synchronous=FULL")
                    cp = SessionEquityCheckpoint(db)
                    session = "2026-11-02"
                    cp.bootstrap(session, D("100000"), "a"*64,
                                 proven_new_book=True)
                    # Establish the lower opening without clearing an earlier halt.
                    for i, opening in enumerate(openings):
                        next_session = f"2026-11-{i+3:02}"
                        state = cp.observe(
                            session_id=session, equity=D(opening),
                            receipt=f"{i+10:064x}", expected_revision=cp.snapshot().revision,
                            reconciled=True, marks_verified=True)
                        self.assertFalse(state.halted)
                        cp.rollover(previous_session=session,
                                    next_session=next_session, opening_equity=D(opening),
                                    opening_receipt=f"{i+20:064x}",
                                    expected_revision=state.revision, reconciled=True,
                                    zero_pending=True, verified_calendar=True)
                        session = next_session
                    current = equity_epoch_snapshot(db, **self.identity)
                    self.assertEqual(current.state.opening_equity, D(openings[-1]))

                    def observe(expected, amount, receipt, **flags):
                        options = dict(reconciled=True, marks_verified=True)
                        options.update(flags)
                        return commit_session_loss_observation(
                            db, expected, equity=D(amount), receipt=receipt*64,
                            **self.identity, **options)

                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(ValueError, "SEPARATE_TRANSACTION"):
                        observe(current, boundary, "1")
                    self.assertTrue(db.in_transaction)
                    db.execute("ROLLBACK")
                    db.execute("PRAGMA synchronous=OFF")
                    with self.assertRaisesRegex(ValueError, "UNSAFE_DURABILITY"):
                        observe(current, boundary, "1")
                    db.execute("PRAGMA synchronous=FULL")
                    with self.assertRaisesRegex(ValueError, "UNVERIFIED_SESSION_MARK"):
                        observe(current, boundary, "1", marks_verified=False)
                    self.assertEqual(equity_epoch_snapshot(db, **self.identity), current)
                    before = observe(current, above, "1")
                    self.assertFalse(before.state.halted)
                    with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
                        observe(current, boundary, "2")
                    stopped = observe(before, boundary, "2")
                    self.assertTrue(stopped.state.halted)
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(observe(stopped, boundary, "2"), stopped)
                    with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_MARK_REPLAY"):
                        observe(stopped, lower, "2")
                    later = observe(stopped, lower, "3")
                    self.assertTrue(later.state.halted)
                    recovered = observe(later, openings[-1], "4")
                    self.assertTrue(recovered.state.halted)
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("CREATE TABLE provisional_order(id INTEGER)")
                    db.execute("ROLLBACK")
                finally:
                    db.close()
                reopened = sqlite3.connect(path, isolation_level=None)
                try:
                    self.assertEqual(equity_epoch_snapshot(reopened, **self.identity),
                                     recovered)
                    self.assertTrue(SessionEquityCheckpoint(reopened).snapshot().halted)
                    self.assertIsNone(reopened.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='provisional_order'"
                    ).fetchone())
                finally:
                    reopened.close()


    def test_strict_observation_rejects_prior_session_and_opening_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                db.execute("PRAGMA synchronous=FULL")
                cp = SessionEquityCheckpoint(db)
                cp.bootstrap("2026-11-02", D("100000"), "a"*64,
                             proven_new_book=True)
                first = cp.observe(
                    session_id="2026-11-02", equity=D("104000"), receipt="d"*64,
                    expected_revision=0, reconciled=True, marks_verified=True)
                final = cp.observe(
                    session_id="2026-11-02", equity=D("105000"), receipt="e"*64,
                    expected_revision=first.revision, reconciled=True,
                    marks_verified=True)
                cp.rollover(previous_session="2026-11-02",
                            next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt="f"*64,
                            expected_revision=final.revision, reconciled=True,
                            zero_pending=True, verified_calendar=True)
            finally:
                db.close()
            db = sqlite3.connect(path, isolation_level=None)
            try:
                db.execute("PRAGMA synchronous=FULL")
                current = equity_epoch_snapshot(db, **self.identity)
                self.assertEqual(current.state.opening_equity, D("105000"))
                self.assertFalse(current.state.halted)
                changes = db.total_changes
                for receipt in ("a", "d", "e", "f"):
                    with self.subTest(receipt=receipt):
                        with self.assertRaisesRegex(ValueError, "NEW_RECEIPT_REQUIRED"):
                            commit_session_loss_observation(
                                db, current, equity=D("105000"), receipt=receipt*64,
                                reconciled=True, marks_verified=True,
                                require_new_receipt=True, **self.identity)
                        self.assertEqual(db.total_changes, changes)
                        self.assertEqual(equity_epoch_snapshot(db, **self.identity),
                                         current)
                        self.assertFalse(db.in_transaction)
                args = dict(equity=D("102900"), receipt="1"*64,
                            reconciled=True, marks_verified=True, **self.identity)
                stopped = commit_session_loss_observation(
                    db, current, require_new_receipt=True, **args)
                self.assertTrue(stopped.state.halted)
                changes = db.total_changes
                self.assertEqual(commit_session_loss_observation(db, stopped, **args),
                                 stopped)
                self.assertEqual(db.total_changes, changes)
            finally:
                db.close()

    def test_loss_commit_process_death_before_and_after_commit(self):
        # Exercise the real checkpoint seam in a fresh interpreter. Simulate
        # loss of the caller before COMMIT or after COMMIT but before ACK.
        # No production fault hooks or simulated broker are involved.
        import subprocess
        import sys

        child = r"""
import os
import sqlite3
import sys
from decimal import Decimal
from alphora.session_equity_history import (
    equity_epoch_snapshot, commit_session_loss_observation,
)

class CrashConnection(sqlite3.Connection):
    armed = False

    def execute(self, sql, *args, **kwargs):
        if self.armed and sql.strip().upper() == "COMMIT":
            if sys.argv[2] == "before":
                os._exit(71)
            super().execute(sql, *args, **kwargs)
            os._exit(72)
        return super().execute(sql, *args, **kwargs)

identity = dict(authority_id="b"*64, account_digest="c"*64, generation=1)
db = sqlite3.connect(sys.argv[1], isolation_level=None, factory=CrashConnection)
db.execute("PRAGMA synchronous=FULL")
expected = equity_epoch_snapshot(db, **identity)
db.armed = True
commit_session_loss_observation(
    db, expected, equity=Decimal("98000"), receipt="d"*64,
    reconciled=True, marks_verified=True, **identity)
raise AssertionError("expected hard process death at COMMIT")
"""
        for phase, exit_code in (("before", 71), ("after", 72)):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "checkpoint.sqlite"
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    db.execute("PRAGMA synchronous=FULL")
                    SessionEquityCheckpoint(db).bootstrap(
                        "2026-11-02", D("100000"), "a"*64,
                        proven_new_book=True)
                    before = equity_epoch_snapshot(db, **self.identity)
                    before = commit_session_loss_observation(
                        db, before, equity=D("100000"), receipt="e"*64,
                        reconciled=True, marks_verified=True, **self.identity)
                finally:
                    db.close()
                proc = subprocess.run(
                    [sys.executable, "-c", child, str(path), phase],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, exit_code,
                                 proc.stdout + proc.stderr)
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    db.execute("PRAGMA synchronous=FULL")
                    recovered = equity_epoch_snapshot(db, **self.identity)
                    args = dict(equity=D("98000"), receipt="d"*64,
                                reconciled=True, marks_verified=True,
                                **self.identity)
                    if phase == "before":
                        self.assertEqual(recovered, before)
                        self.assertFalse(recovered.state.halted)
                        # Recovery of the old unhalted state must not turn a
                        # retained high mark into a new admission observation.
                        changes = db.total_changes
                        with self.assertRaisesRegex(ValueError, "NEW_RECEIPT_REQUIRED"):
                            commit_session_loss_observation(
                                db, recovered, equity=D("100000"), receipt="e"*64,
                                reconciled=True, marks_verified=True,
                                require_new_receipt=True, **self.identity)
                        self.assertEqual(db.total_changes, changes)
                        self.assertEqual(equity_epoch_snapshot(db, **self.identity), recovered)
                        stopped = commit_session_loss_observation(
                            db, recovered, require_new_receipt=True, **args)
                    else:
                        self.assertTrue(recovered.state.halted)
                        self.assertEqual(recovered.state.revision,
                                         before.state.revision + 1)
                        with self.assertRaisesRegex(ValueError, "STALE_EQUITY_EPOCH"):
                            commit_session_loss_observation(db, before, **args)
                        stopped = recovered
                    self.assertTrue(stopped.state.halted)
                    changes = db.total_changes
                    self.assertEqual(
                        commit_session_loss_observation(db, stopped, **args),
                        stopped)
                    self.assertEqual(db.total_changes, changes)
                    for amount, receipt in (("98000", "d"), ("100000", "e")):
                        with self.assertRaisesRegex(ValueError, "NEW_RECEIPT_REQUIRED"):
                            commit_session_loss_observation(
                                db, stopped, equity=D(amount), receipt=receipt*64,
                                reconciled=True, marks_verified=True,
                                require_new_receipt=True, **self.identity)
                    with self.assertRaisesRegex(ValueError, "RECEIPT_MODE_INVALID"):
                        commit_session_loss_observation(
                            db, stopped, require_new_receipt=1, **args)
                    self.assertEqual(db.total_changes, changes)
                    self.assertEqual(equity_epoch_snapshot(db, **self.identity),
                                     stopped)
                finally:
                    db.close()


class OpeningSourcePersistenceTests(unittest.TestCase):
    """Inert file-backed provenance transition; no operational activation."""

    def test_source_persistence_rollback_retry_and_cross_session_replay(self):
        identity = dict(authority_id="a"*64, account_digest="b"*64, generation=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                before = equity_epoch_snapshot(db, **identity)
                args = dict(previous_session="2026-11-02", next_session="2026-11-03",
                            opening_equity=D("105000"), opening_receipt="3"*64,
                            opening_source_receipt="4"*64, expected_revision=1,
                            reconciled=True, zero_pending=True, verified_calendar=True)
                db.execute("BEGIN IMMEDIATE")
                store.rollover(**args)
                tentative = equity_epoch_snapshot(db, **identity)
                self.assertNotEqual(tentative, before)
                db.execute("ROLLBACK")
                self.assertEqual(equity_epoch_snapshot(db, **identity), before)
                store.rollover(**args)
                opened = equity_epoch_snapshot(db, **identity)
                self.assertEqual(opened, tentative)
                db.close()
                db = sqlite3.connect(path, isolation_level=None)
                store = SessionEquityCheckpoint(db)
                self.assertEqual(equity_epoch_snapshot(db, **identity), opened)
                self.assertEqual(db.execute(
                    "SELECT opening_receipt,opening_source_receipt "
                    "FROM session_equity_rollovers").fetchone(), ("3"*64, "4"*64))
                changes = db.total_changes
                self.assertEqual(store.rollover(**args), opened.state)
                for source in (None, "5"*64):
                    with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_REPLAY"):
                        store.rollover(**dict(args, opening_source_receipt=source))
                self.assertEqual(db.total_changes, changes)
                db.execute("PRAGMA synchronous=FULL")
                with self.assertRaisesRegex(ValueError, "LOSS_OBSERVATION_NEW_RECEIPT_REQUIRED"):
                    commit_session_loss_observation(
                        db, opened, **identity, equity=D("105000"), receipt="4"*64,
                        reconciled=True, marks_verified=True, require_new_receipt=True)
                store.observe(session_id="2026-11-03", equity=D("105000"),
                              receipt="6"*64, expected_revision=2,
                              reconciled=True, marks_verified=True)
                second = dict(args, previous_session="2026-11-03",
                              next_session="2026-11-04", expected_revision=3,
                              opening_receipt="7"*64)
                before_second = equity_epoch_snapshot(db, **identity)
                for source, error in (("4"*64, "ROLLOVER_SOURCE_RECEIPT_REUSED"),
                                      (None, "ROLLOVER_SOURCE_REQUIRED")):
                    with self.assertRaisesRegex(ValueError, error):
                        store.rollover(**dict(second, opening_source_receipt=source))
                self.assertEqual(equity_epoch_snapshot(db, **identity), before_second)
                next_state = store.rollover(**dict(second, opening_source_receipt="8"*64))
                self.assertEqual(next_state.opening_equity, D("105000"))
                self.assertTrue(store.observe(
                    session_id=next_state.session_id, equity=D("102900"),
                    receipt="9"*64, expected_revision=next_state.revision,
                    reconciled=True, marks_verified=True).halted)
            finally:
                db.close()

    def test_direct_observation_rejects_retained_provenance_after_restart(self):
        identity = dict(authority_id="a"*64, account_digest="b"*64, generation=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "direct.sqlite"
            db = sqlite3.connect(path, isolation_level=None)
            try:
                store = SessionEquityCheckpoint(db)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)
                store.observe(session_id="2026-11-02", equity=D("105000"),
                              receipt="2"*64, expected_revision=0,
                              reconciled=True, marks_verified=True)
                store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                               opening_equity=D("105000"), opening_receipt="3"*64,
                               opening_source_receipt="4"*64, expected_revision=1,
                               reconciled=True, zero_pending=True, verified_calendar=True)
                db.close()
                db = sqlite3.connect(path, isolation_level=None)
                store = SessionEquityCheckpoint(db)
                before = equity_epoch_snapshot(db, **identity)
                changes = db.total_changes
                dump = tuple(db.iterdump())
                args = dict(session_id="2026-11-03", equity=D("105000"),
                            expected_revision=2, reconciled=True, marks_verified=True)
                for receipt in ("1"*64, "2"*64, "3"*64, "4"*64):
                    with self.subTest(receipt=receipt):
                        with self.assertRaisesRegex(ValueError, "HISTORICAL_SESSION_MARK_RECEIPT"):
                            store.observe(**args, receipt=receipt)
                        self.assertEqual(equity_epoch_snapshot(db, **identity), before)
                        self.assertEqual(db.total_changes, changes)
                        self.assertEqual(tuple(db.iterdump()), dump)
                        self.assertFalse(db.in_transaction)
                fresh = dict(args, equity=D("102900"), receipt="5"*64)
                state = store.observe(**fresh)
                self.assertTrue(state.halted)
                changes = db.total_changes
                self.assertEqual(store.observe(**fresh), state)
                self.assertEqual(db.total_changes, changes)
                with self.assertRaisesRegex(ValueError, "CONFLICTING_SESSION_MARK_REPLAY"):
                    store.observe(**dict(fresh, equity=D("105000")))
                self.assertEqual(store.snapshot(), state)
            finally:
                db.close()

    def test_source_aware_history_rejects_multi_transition_corruption(self):
        identity = dict(authority_id="a"*64, account_digest="b"*64, generation=1)
        # Change only a receipt or provenance flag; preserve the financial
        # amounts, ordinal and revision chain and restore the real trigger.
        # This models local record corruption, not protection against a
        # complete database replacement or an authenticated source forgery.
        mutations = (
            ("prior raw source reused", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("4"*64,)),
            ("prior derived receipt reused", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("3"*64,)),
            ("prior mark reused as source", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=? WHERE ordinal=2", ("5"*64,)),
            ("known source downgrade", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=NULL WHERE ordinal=2", ()),
            ("unknown source promotion", "rollovers",
             "UPDATE session_equity_rollovers SET opening_source_receipt=NULL WHERE ordinal=1", ()),
            ("historical non-final mark collision", "marks",
             "UPDATE session_equity_marks SET receipt=? WHERE session_id=? AND observation_number=1",
             ("4"*64, "2026-11-03")),
            ("active non-final mark collision", "marks",
             "UPDATE session_equity_marks SET receipt=? WHERE session_id=? AND observation_number=1",
             ("4"*64, "2026-11-04")),
        )
        with tempfile.TemporaryDirectory() as directory:
            baseline = sqlite3.connect(":memory:", isolation_level=None)
            try:
                store = SessionEquityCheckpoint(baseline)
                store.bootstrap("2026-11-02", D("100000"), "1"*64,
                                proven_new_book=True)

                def mark(amount, receipt):
                    state = store.snapshot()
                    return store.observe(
                        session_id=state.session_id, equity=D(amount),
                        receipt=receipt*64, expected_revision=state.revision,
                        reconciled=True, marks_verified=True)

                def roll(next_session, amount, derived, source):
                    state = store.snapshot()
                    return store.rollover(
                        previous_session=state.session_id, next_session=next_session,
                        opening_equity=D(amount), opening_receipt=derived*64,
                        opening_source_receipt=source*64,
                        expected_revision=state.revision, reconciled=True,
                        zero_pending=True, verified_calendar=True)

                mark("105000", "2")
                roll("2026-11-03", "105000", "3", "4")
                mark("105500", "5")
                mark("106000", "6")
                roll("2026-11-04", "106000", "7", "8")
                mark("105500", "9")
                mark("105000", "a")
                healthy = equity_epoch_snapshot(baseline, **identity)
                self.assertEqual(healthy.state.revision, 7)
                self.assertEqual(healthy.state.opening_equity, D("106000"))
                self.assertFalse(healthy.state.halted)
                for index, (label, table, sql, params) in enumerate(mutations):
                    with self.subTest(corruption=label):
                        path = Path(directory) / f"corrupt-{index}.sqlite"
                        with sqlite3.connect(path, isolation_level=None) as writer:
                            baseline.backup(writer)
                            self.assertEqual(equity_epoch_snapshot(writer, **identity), healthy)
                            trigger = f"session_equity_{table}_no_update"
                            trigger_sql = writer.execute(
                                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                                (trigger,)).fetchone()[0]
                            writer.execute("BEGIN IMMEDIATE")
                            writer.execute(f"DROP TRIGGER {trigger}")
                            self.assertEqual(writer.execute(sql, params).rowcount, 1)
                            writer.execute(trigger_sql)
                            writer.execute("COMMIT")
                        writer.close()
                        reopened = sqlite3.connect(path, isolation_level=None)
                        try:
                            changes = reopened.total_changes
                            dump = tuple(reopened.iterdump())
                            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                                SessionEquityCheckpoint(reopened).snapshot()
                            with self.assertRaisesRegex(ValueError, "SESSION_CHECKPOINT_CORRUPT"):
                                equity_epoch_snapshot(reopened, **identity)
                            self.assertEqual(reopened.total_changes, changes)
                            self.assertEqual(tuple(reopened.iterdump()), dump)
                            self.assertFalse(reopened.in_transaction)
                        finally:
                            reopened.close()
                self.assertEqual(equity_epoch_snapshot(baseline, **identity), healthy)
            finally:
                baseline.close()

    def test_unknown_prior_source_cannot_be_promoted(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        store = SessionEquityCheckpoint(db)
        store.bootstrap("2026-11-02", D("100000"), "1"*64, proven_new_book=True)
        store.observe(session_id="2026-11-02", equity=D("105000"),
                      receipt="2"*64, expected_revision=0,
                      reconciled=True, marks_verified=True)
        store.rollover(previous_session="2026-11-02", next_session="2026-11-03",
                       opening_equity=D("105000"), opening_receipt="3"*64,
                       expected_revision=1, reconciled=True, zero_pending=True,
                       verified_calendar=True)
        prior = store.observe(session_id="2026-11-03", equity=D("105000"),
                              receipt="4"*64, expected_revision=2,
                              reconciled=True, marks_verified=True)
        with self.assertRaisesRegex(ValueError, "ROLLOVER_SOURCE_HISTORY_UNKNOWN"):
            store.rollover(previous_session="2026-11-03", next_session="2026-11-04",
                           opening_equity=D("105000"), opening_receipt="5"*64,
                           opening_source_receipt="6"*64, expected_revision=3,
                           reconciled=True, zero_pending=True, verified_calendar=True)
        self.assertEqual(store.snapshot(), prior)
