"""Combined offline fixture evidence; no authenticated gate or runtime authority."""
from contextlib import contextmanager
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointGuardedProviderStore
from test_session_authority_checkpoint_admission import Gate
from test_replay_segment_seals import store, cmd, BUY, FILL, EXIT


class LostCommitReply:
    def __init__(self, replay):
        self.replay = replay

    @contextmanager
    def transaction(self):
        with self.replay.transaction() as tx:
            yield tx
        raise RuntimeError("replay commit reply lost")


class GuardedReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / "venue.db"
        self.backup = root / "old.db"
        self.gate_path = root / "gate.db"
        self.authority = "a" * 64
        self.config = dict(max_events=4, reserve_exit_capacity=True,
                           capacity_transitions=True)
        self.replay = store(self.path, **self.config)
        self.replay.enroll_new()
        self.initial = self.replay.checkpoint_digest_fixture()
        self.gate = Gate(self.gate_path, self.authority, initial=self.initial)
        with sqlite3.connect(self.path) as source, sqlite3.connect(self.backup) as dest:
            source.backup(dest)

    def wrapper(self, replay=None, gate=None):
        return CheckpointGuardedProviderStore(
            replay if replay is not None else store(self.path, **self.config),
            gate if gate is not None else Gate(self.gate_path, self.authority),
            authority_id=self.authority)

    def test_guarded_expansion_exit_and_historical_retry(self):
        with self.wrapper().transaction() as tx:
            ack = tx.execute_fixture("buy", BUY)
            fill = tx.execute_fixture("fill", FILL)
            tx.execute_fixture("mark", EXIT)
            held = tx.checkpoint_digest()
        self.assertEqual(self.gate.state(), (1, held, None))
        _, pin, _ = self.replay.capacity_checkpoint_fixture()
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        close = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
        with self.wrapper().transaction() as tx:
            expansion = tx.expand_capacity_fixture(
                "expand", old_capacity=4, new_capacity=6, expected_anchor=pin)
            self.assertTrue(tx.execute_fixture("sell", sell)["accepted"])
            receipt = tx.execute_fixture("exit", close)
            successor = tx.checkpoint_digest()
        self.assertEqual(len(receipt), 1)
        self.assertEqual(self.gate.state(), (2, successor, None))
        cold = store(self.path, **self.config)
        self.assertEqual(cold.checkpoint_digest_fixture(), successor)
        self.assertEqual(cold.inspect_fixture().positions(), ())
        self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("99999.96"))
        self.assertEqual(cold.inspect_fixture().account_snapshot().reserved_cash, D("0"))
        with self.wrapper(cold).transaction() as tx:
            self.assertEqual(tx.execute_fixture("buy", BUY), ack)
            self.assertEqual(tx.execute_fixture("fill", FILL), fill)
            self.assertEqual(tx.expand_capacity_fixture(
                "expand", old_capacity=4, new_capacity=6, expected_anchor=pin), expansion)
            self.assertEqual(tx.execute_fixture("exit", close), receipt)
            self.assertEqual(tx.checkpoint_digest(), successor)
        self.assertEqual(self.gate.state(), (3, successor, None))

    def test_valid_old_backup_rejected_before_body(self):
        with self.wrapper().transaction() as tx:
            tx.execute_fixture("buy", BUY)
            successor = tx.checkpoint_digest()
        old = store(self.backup, **self.config)
        self.assertEqual(old.checkpoint_digest_fixture(), self.initial)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper(old).transaction():
                self.fail("restored journal admitted")
        self.assertEqual(old.checkpoint_digest_fixture(), self.initial)
        self.assertEqual(self.gate.state()[:2], (1, successor))
        self.assertIsNotNone(self.gate.state()[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper().transaction():
                self.fail("competing admission allowed")

    def test_lost_replay_commit_reply_retains_pending_gate(self):
        with self.assertRaisesRegex(RuntimeError, "replay commit reply lost"):
            with self.wrapper(LostCommitReply(self.replay)).transaction() as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                successor = tx.checkpoint_digest()
        cold = store(self.path, **self.config)
        self.assertEqual(cold.checkpoint_digest_fixture(), successor)
        self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("99899.99"))
        self.assertEqual(self.gate.state()[:2], (0, self.initial))
        self.assertIsNotNone(self.gate.state()[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with self.wrapper(cold).transaction():
                self.fail("ambiguous commit admitted")

    def test_lost_gate_reply_preserves_committed_successor(self):
        with self.assertRaisesRegex(RuntimeError, "gate commit reply lost"):
            with self.wrapper(gate=Gate(self.gate_path, self.authority,
                                        lost_reply=True)).transaction() as tx:
                tx.execute_fixture("buy", BUY)
                successor = tx.checkpoint_digest()
        self.assertEqual(self.gate.state(), (1, successor, None))
        self.assertEqual(self.replay.checkpoint_digest_fixture(), successor)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper(store(self.backup, **self.config)).transaction():
                self.fail("restored journal admitted after lost confirmation")

    def test_unfenced_legacy_writer_detected_not_prevented(self):
        # A deliberate negative control: direct fixture writers remain unfenced.
        self.replay.execute_fixture("buy", BUY)
        mutated = self.replay.checkpoint_digest_fixture()
        self.assertNotEqual(mutated, self.initial)
        with self.assertRaisesRegex(ValueError, "RESTORE_MISMATCH"):
            with self.wrapper().transaction():
                self.fail("untracked prefix admitted")
        self.assertEqual(self.replay.checkpoint_digest_fixture(), mutated)
        self.assertIsNotNone(self.gate.state()[2])


    def test_guarded_enrollment_rejects_public_writer_bypasses(self):
        # A new explicitly guarded generation, never an in-place migration.
        path = self.path.with_name("guarded.db")
        gate_path = self.path.with_name("guarded-gate.db")
        config = dict(self.config, guarded_authority=self.authority)
        guarded = store(path, **config)
        guarded.enroll_new()
        initial = guarded.checkpoint_digest_fixture()
        gate = Gate(gate_path, self.authority, initial=initial)
        _, pin, _ = guarded.capacity_checkpoint_fixture()
        with self.assertRaisesRegex(ValueError, "REPLAY_GUARDED_WRITER_REQUIRED"):
            guarded.execute_fixture("buy", BUY)
        with self.assertRaisesRegex(ValueError, "REPLAY_GUARDED_WRITER_REQUIRED"):
            guarded.expand_capacity_fixture(
                "expand", old_capacity=4, new_capacity=6, expected_anchor=pin)
        with self.assertRaisesRegex(ValueError, "REPLAY_GUARDED_WRITER_REQUIRED"):
            with guarded.transaction():
                self.fail("raw transaction admitted")
        legacy = store(path, **self.config)
        with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
            legacy.execute_fixture("buy", BUY)
        with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
            with legacy.transaction() as tx:
                tx.execute_fixture("buy", BUY)
        foreign = store(path, **dict(self.config, guarded_authority="b" * 64))
        with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
            foreign.checkpoint_digest_fixture()
        self.assertEqual(guarded.checkpoint_digest_fixture(), initial)
        self.assertEqual(gate.state(), (0, initial, None))
        with guarded.guarded_transaction_fixture(gate) as tx:
            tx.execute_fixture("buy", BUY)
            tx.execute_fixture("fill", FILL)
            tx.execute_fixture("mark", EXIT)
            held = tx.checkpoint_digest()
        self.assertEqual(gate.state(), (1, held, None))
        cold = store(path, **config)
        _, pin, _ = cold.capacity_checkpoint_fixture()
        with cold.guarded_transaction_fixture(gate) as tx:
            tx.expand_capacity_fixture(
                "expand", old_capacity=4, new_capacity=6, expected_anchor=pin)
            tx.execute_fixture("sell", cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33"))
            tx.execute_fixture("exit", cmd("advance", {"SPY": "33.33"},
                                          "2026-11-30T15:02:00+00:00"))
            successor = tx.checkpoint_digest()
        self.assertEqual(gate.state(), (2, successor, None))
        self.assertEqual(cold.inspect_fixture().positions(), ())
        self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("99999.96"))
        self.assertEqual(cold.inspect_fixture().account_snapshot().reserved_cash, D("0"))
        with self.assertRaisesRegex(ValueError, "REPLAY_GUARDED_WRITER_REQUIRED"):
            cold.execute_fixture("buy", BUY)
        self.assertEqual(cold.checkpoint_digest_fixture(), successor)

    def test_absolute_capacity_blocks_protective_exit_even_with_guard(self):
        # Negative control: the hard ceiling is still an operational blocker.
        # Do not treat a passing defect reproducer as a safe exit guarantee.
        path = self.path.with_name("ceiling.db")
        config = dict(self.config, max_events=256,
                      guarded_authority=self.authority)
        replay = store(path, **config)
        replay.enroll_new()
        gate = Gate(self.path.with_name("ceiling-gate.db"), self.authority,
                    initial=replay.checkpoint_digest_fixture())
        with replay.guarded_transaction_fixture(gate) as tx:
            ack = tx.execute_fixture("buy", BUY)
            fill = tx.execute_fixture("fill", FILL)
            # Valid marks consume logical events even without working orders.
            # Keep the timestamp constant (nondecreasing) to isolate capacity.
            for index in range(253):
                self.assertEqual(tx.execute_fixture("mark-%d" % index, EXIT), [])
            self.assertEqual(tx.execute_fixture("buy", BUY), ack)
            self.assertEqual(tx.execute_fixture("fill", FILL), fill)
            before_digest = tx.checkpoint_digest()
        n, anchor, capacity = replay.capacity_checkpoint_fixture()
        self.assertEqual((n, capacity), (255, 256))
        self.assertEqual(gate.state(), (1, before_digest, None))
        before = replay.inspect_fixture()
        self.assertEqual(before.account_snapshot().cash, D("99899.99"))
        self.assertEqual(before._positions["SPY"], [3, D("100.01")])
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        with self.assertRaisesRegex(ValueError, "^REPLAY_CAPACITY$"):
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("sell", sell)
        cold = store(path, **config)
        self.assertEqual(cold.capacity_checkpoint_fixture(), (n, anchor, capacity))
        self.assertEqual(cold.checkpoint_digest_fixture(), before_digest)
        self.assertEqual(cold.inspect_fixture().account_snapshot(),
                         before.account_snapshot())
        self.assertEqual(cold.inspect_fixture().positions(), before.positions())
        self.assertEqual(cold.inspect_fixture().open_orders(), ())
        self.assertEqual(gate.state()[:2], (1, before_digest))
        self.assertIsNotNone(gate.state()[2])
        with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
            with cold.guarded_transaction_fixture(gate):
                self.fail("pending gate admitted after capacity failure")
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (255,))
            self.assertEqual(db.execute("SELECT count(*) FROM segment_seals").fetchone(),
                             (127,))
            self.assertIsNone(db.execute("SELECT receipt FROM events WHERE operation='sell'")
                              .fetchone())

    def test_replacement_gate_can_admit_restored_guarded_prefix_negative_control(self):
        # Same-authority caller-supplied gates are not independently pinned.
        # This is deliberately a defect reproducer, not a recovery procedure.
        path = self.path.with_name("pinned-provider.db")
        backup = self.path.with_name("pinned-provider-old.db")
        config = dict(self.config, guarded_authority=self.authority)
        replay = store(path, **config)
        replay.enroll_new()
        initial = replay.checkpoint_digest_fixture()
        gate = Gate(self.path.with_name("original-gate.db"), self.authority,
                    initial=initial)
        with sqlite3.connect(path) as source, sqlite3.connect(backup) as dest:
            source.backup(dest)
        with replay.guarded_transaction_fixture(gate) as tx:
            tx.execute_fixture("buy", BUY)
            tx.execute_fixture("fill", FILL)
            confirmed = tx.checkpoint_digest()
        self.assertEqual(gate.state(), (1, confirmed, None))
        old = store(backup, **config)
        self.assertEqual(old.checkpoint_digest_fixture(), initial)
        replacement = Gate(self.path.with_name("replacement-gate.db"),
                           self.authority, initial=initial)
        with old.guarded_transaction_fixture(replacement) as tx:
            self.assertEqual(tx.execute_fixture("replacement-mark", EXIT), [])
            divergent = tx.checkpoint_digest()
        self.assertNotEqual(divergent, confirmed)
        self.assertEqual(replacement.state(), (1, divergent, None))
        self.assertEqual(gate.state(), (1, confirmed, None))
        self.assertEqual(replay.inspect_fixture().account_snapshot().cash, D("99899.99"))
        self.assertEqual(old.inspect_fixture().account_snapshot().cash, D("100000.00"))
        self.assertEqual(old.inspect_fixture().positions(), ())

    def test_local_sealed_archive_exit_across_old_ceiling(self):
        path = self.path.with_name("archive.db")
        config = dict(self.config, max_events=256, capacity_transitions=False,
                      guarded_authority=self.authority, archive_sealed_fixture=True)
        replay = store(path, **config)
        replay.enroll_new()
        gate = Gate(self.path.with_name("archive-gate.db"), self.authority,
                    initial=replay.checkpoint_digest_fixture())
        with replay.guarded_transaction_fixture(gate) as tx:
            ack = tx.execute_fixture("buy", BUY)
            fill = tx.execute_fixture("fill", FILL)
            for index in range(253):
                tx.execute_fixture("mark-%d" % index, EXIT)
        self.assertEqual(replay.capacity_checkpoint_fixture()[0], 255)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM archive_events").fetchone(), (254,))
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (1,))
        cold = store(path, **config)
        sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
        close = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
        with cold.guarded_transaction_fixture(gate) as tx:
            self.assertTrue(tx.execute_fixture("sell", sell)["accepted"])
            self.assertEqual(len(tx.execute_fixture("exit", close)), 1)
            self.assertEqual(tx.execute_fixture("buy", BUY), ack)
            self.assertEqual(tx.execute_fixture("fill", FILL), fill)
            successor = tx.checkpoint_digest()
        cold = store(path, **config)
        self.assertEqual(cold.checkpoint_digest_fixture(), successor)
        self.assertEqual(cold.capacity_checkpoint_fixture()[0], 257)
        self.assertEqual(cold.inspect_fixture().positions(), ())
        self.assertEqual(cold.inspect_fixture().account_snapshot().cash, D("99999.96"))
        self.assertEqual(cold.inspect_fixture().account_snapshot().reserved_cash, D("0"))
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM archive_events").fetchone(), (256,))
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM segment_seals").fetchone(), (128,))
            db.execute("UPDATE archive_events SET receipt='[]' WHERE seq=1")
        with self.assertRaisesRegex(ValueError, "REPLAY_HISTORY_DIGEST"):
            cold.checkpoint_digest_fixture()

    def test_local_sealed_archive_move_failure_rolls_back(self):
        path = self.path.with_name("archive-failure.db")
        config = dict(self.config, capacity_transitions=False,
                      guarded_authority=self.authority, archive_sealed_fixture=True)
        replay = store(path, **config)
        replay.enroll_new()
        gate = Gate(self.path.with_name("archive-failure-gate.db"), self.authority,
                    initial=replay.checkpoint_digest_fixture())
        with replay.guarded_transaction_fixture(gate) as tx:
            tx.execute_fixture("buy", BUY)
            predecessor = tx.checkpoint_digest()
        with sqlite3.connect(path) as db:
            db.execute("CREATE TRIGGER reject_archive BEFORE INSERT ON archive_events "
                       "BEGIN SELECT RAISE(ABORT, 'archive failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "archive failure"):
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("fill", FILL)
        cold = store(path, **config)
        self.assertEqual(cold.checkpoint_digest_fixture(), predecessor)
        self.assertEqual(gate.state()[:2], (1, predecessor))
        self.assertIsNotNone(gate.state()[2])
        self.assertEqual(cold.capacity_checkpoint_fixture()[0], 1)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM archive_events").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM segment_seals").fetchone(), (0,))
