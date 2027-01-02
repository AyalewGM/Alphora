"""Restricted protected synthetic settlement; no operational or market claim."""
from contextlib import closing, contextmanager
from datetime import timedelta, timezone
from decimal import Decimal as D
from functools import partial
from pathlib import Path
import hashlib
import json
import multiprocessing
import os
import sqlite3
import tempfile
import unittest

from alphora._financial_capacity_reservation import (
    _append_capacity_reservation_locked, _capacity_history_locked,
    _capacity_request_digest, _first_full_buy_settlement_request_digest,
)
from alphora._financial_genesis import _create_financial_store
from alphora._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _StagedCommitFence, _publish_loss,
)
from alphora._financial_preflight import (
    _financial_state_commitment_locked, _reference_financial_catalog,
)
from alphora._local_settlement_cursor import _SettlementCursor, _observed_rows
from alphora._local_full_buy import _local_settlement_scope
from alphora._pinned_local_settlement import (
    _settle_pinned_first_buy, _recover_pinned_first_buy_settlement,
    _classify_pinned_first_buy_settlement, _post_pinned_incurred_first_buy,
)
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora._settlement_effect_projection import _project_source, _quantity_capacity_evidence
from alphora._settlement_request_evidence import _hash
from alphora.broker.base import FillEvent
from alphora.orders import FillView
import test_checkpoint_admission_pin_regressions as fixture
from test_v3_settled_admission import GENESIS, IDENTITY, commitment



def _seed_reference_first_fill_journal(db, venue):
    """Fixture-only independent expected journal for the known first fill."""
    orders, fills, events = venue.snapshot()
    assert len(orders) == len(fills) == 1 and len(events) == 2
    order, = orders
    assert order[2:4] == (fixture.SESSION, "r1")
    assert [(e[0], e[1], e[3], e[5]) for e in events] == [
        (1, "accept", "ACCEPTED", None), (2, "filled", "FILLED", "fill-1")]
    prior = "0" * 64
    for event, settlement in zip(events, ((None, None, None),
                                         (fixture.SESSION, "r1", "fill-1"))):
        fields = (event[0], event[1], event[3], fixture.SESSION, "r1",
                  *settlement, prior)
        encoded = json.dumps((fields, order, event), ensure_ascii=True,
                             separators=(",", ":")).encode("ascii")
        digest = hashlib.sha256(b"alphora-settlement-journal-v1\0" + encoded).hexdigest()
        db.execute("INSERT INTO local_settlement_journal_v1 VALUES (?,?,?,?,?,?,?,?,?,?)",
                   fields + (digest,))
        prior = digest


def _die_at_settlement_cut(registry, call, cut, post=_settle_pinned_first_buy):
    """Exit a fresh interpreter with no cleanup, at a specific mutation cut."""
    from unittest.mock import patch
    with patch("alphora._pinned_local_settlement." + cut,
               side_effect=lambda *a, **kw: os._exit(79)):
        post(registry, **call)
    raise AssertionError("settlement did not reach intended process-death cut")


def _die_after_consumption(registry, call, post=_settle_pinned_first_buy):
    """Cut after the real fence durably consumes, before financial COMMIT."""
    from unittest.mock import patch
    original = _StagedCommitFence.hold

    @contextmanager
    def cut(fence, db):
        with original(fence, db):
            os._exit(79)
            yield  # pragma: no cover -- abrupt process death

    with patch.object(_StagedCommitFence, "hold", cut):
        post(registry, **call)
    raise AssertionError("settlement did not reach consumed fence")


def _die_at_sell_admission_cut(registry, call, cut):
    """A fresh process dies at the real SELL admission durability boundary."""
    from time import monotonic_ns
    from unittest.mock import patch
    from alphora._pinned_full_sell_admission import _admit_pinned_full_sell

    call = dict(call, observe=lambda scope: (scope, True),
                observation_deadline_ns=monotonic_ns() + 120_000_000_000)
    if cut == "sell_precommit":
        _die_after_consumption(registry, call, post=_admit_pinned_full_sell)
    elif cut == "sell_postcommit":
        with patch("alphora._pinned_full_sell_admission._finalize_committed_operation",
                   side_effect=lambda *a, **kw: os._exit(79)):
            _admit_pinned_full_sell(registry, **call)
    raise AssertionError("SELL admission did not reach intended process-death cut")


def _die_at_full_sell_settlement_cut(registry, call, cut):
    """Kill a fresh interpreter at the second economic posting boundary."""
    from time import monotonic_ns
    from unittest.mock import patch
    from alphora._pinned_full_sell_settlement import _settle_pinned_full_sell

    call = dict(call, observe=lambda scope: (scope, True),
                observation_deadline_ns=monotonic_ns() + 120_000_000_000)
    if cut == "settlement_precommit":
        _die_after_consumption(registry, call, post=_settle_pinned_full_sell)
    elif cut == "settlement_postcommit":
        with patch("alphora._pinned_full_sell_settlement._finalize_committed_operation",
                   side_effect=lambda *a, **kw: os._exit(79)):
            _settle_pinned_full_sell(registry, **call)
    raise AssertionError("second settlement did not reach intended process-death cut")


def _pause_at_fence(registry, call, ready, release, expect_loss,
                    post=_settle_pinned_first_buy):
    """A separate writer pauses after all provisional writes, before consume."""
    from unittest.mock import patch
    original = _StagedCommitFence.hold

    @contextmanager
    def pause(fence, db):
        ready.set()
        if not release.wait(25):
            raise AssertionError("parent failed to release fence")
        with original(fence, db):
            yield

    with patch.object(_StagedCommitFence, "hold", pause):
        if expect_loss:
            try:
                post(registry, **call)
            except ValueError:
                if not ready.is_set():
                    raise AssertionError("rejected before the intended fence cut")
            else:
                raise AssertionError("settlement succeeded despite durable LOSS")
        else:
            result, _, _ = post(registry, **call)
            if (result.status, result.filled) != ("FILLED", 100):
                raise AssertionError("first contender did not settle")


def _pause_after_consumption(registry, call, ready, release, locked):
    """Pause at the real consumed transition, or inside the reacquired lock."""
    from unittest.mock import patch
    from alphora import _financial_operation_registry as registry_module

    def pause():
        ready.set()
        if not release.wait(25):
            raise AssertionError("parent failed to release consumed fence")

    original_transition = registry_module._transition
    original_hold = _StagedCommitFence.hold

    def transition(*args, **kwargs):
        result = original_transition(*args, **kwargs)
        if result[11] == "settle" and result[13] == 1:
            # _transition has committed and closed its cold-read connection.
            pause()
        return result

    @contextmanager
    def hold(fence, db):
        with original_hold(fence, db):
            pause()
            yield

    if locked:
        with patch.object(_StagedCommitFence, "hold", hold):
            result, _, _ = _settle_pinned_first_buy(registry, **call)
            if not ready.is_set() or (result.status, result.filled) != ("FILLED", 100):
                raise AssertionError("locked fence did not settle")
    else:
        with patch.object(registry_module, "_transition", transition):
            try:
                _settle_pinned_first_buy(registry, **call)
            except ValueError:
                if not ready.is_set():
                    raise AssertionError("rejected before durable consume")
            else:
                raise AssertionError("settlement succeeded despite durable postconsume LOSS")


def _pause_classifier(registry, recovery, expected_pending, ready, release):
    """Pause the real classifier after reading under its registry lock."""
    from unittest.mock import patch
    from alphora import _pinned_local_settlement as settlement
    original = settlement._read

    def read(db, identity):
        row = original(db, identity)
        ready.set()
        if not release.wait(25):
            raise AssertionError("parent failed to release classifier")
        return row

    with patch.object(settlement, "_read", read):
        result = _classify_pinned_first_buy_settlement(registry, **recovery)
    if result != ("COMMITTED_SUCCESSOR_PENDING", expected_pending):
        raise AssertionError("unexpected classification at locked cut")


def _cold_settlement_recovery(registry, recovery, expected_final):
    if _recover_pinned_first_buy_settlement(registry, **recovery) != expected_final:
        raise AssertionError("unexpected cold settlement recovery row")


def _cold_owner_loss_recovery(root, expected_final):
    from alphora._owner_loss_settlement_recovery import finalize_owner_pinned_loss_successor
    if finalize_owner_pinned_loss_successor(trust_root=root) != expected_final:
        raise AssertionError("unexpected owner-pinned cold settlement recovery row")


def _die_during_owner_loss_post(root, evidence, fill, cut):
    """Kill the actual owner posting path at a named durable boundary."""
    from unittest.mock import patch
    from alphora._owner_loss_settlement_recovery import _post_owner_pinned_loss_incurred
    from alphora._pinned_loss_incurred import _LossIncurredCommitFence

    original = _LossIncurredCommitFence.hold

    @contextmanager
    def before_commit(fence, db):
        with original(fence, db):
            os._exit(79)
            yield  # pragma: no cover -- abrupt exit

    if cut == "before_commit":
        with patch.object(_LossIncurredCommitFence, "hold", before_commit):
            _post_owner_pinned_loss_incurred(trust_root=root, evidence=evidence, fill=fill)
    elif cut == "after_commit":
        with patch("alphora._financial_operation_finalization._finalize_committed_operation",
                   side_effect=lambda *args, **kwargs: os._exit(79)):
            _post_owner_pinned_loss_incurred(trust_root=root, evidence=evidence, fill=fill)
    raise AssertionError("owner LOSS posting did not reach the intended cut")


def _competing_owner_loss_post(root, evidence, fill, ready, start):
    """Two independent interpreters submit the same authenticated receipt."""
    from alphora._owner_loss_settlement_recovery import _post_owner_pinned_loss_incurred
    ready.set()
    if not start.wait(25):
        raise AssertionError("parent did not start owner contention")
    try:
        result, snapshot, final = _post_owner_pinned_loss_incurred(
            trust_root=root, evidence=evidence, fill=fill)
    except ValueError as exc:
        if str(exc) != "PINNED_FIRST_SETTLEMENT_UNVERIFIED":
            raise
        raise SystemExit(23) from exc
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        raise SystemExit(24) from exc
    if ((result.status, result.filled) != ("FILLED", 100)
            or (snapshot.cash, snapshot.reserved_cash) != (D(95099), D(0))
            or final[9] != 2):
        raise AssertionError("unexpected successful owner settlement")


class PinnedFirstSettlementTests(unittest.TestCase):
    def _race_owner_loss_post(self, root, evidence, fill):
        ctx = multiprocessing.get_context("spawn")
        start = ctx.Event()
        ready = [ctx.Event(), ctx.Event()]
        processes = [ctx.Process(target=_competing_owner_loss_post,
                                 args=(root, evidence, fill, event, start))
                     for event in ready]
        started = []
        try:
            for process in processes:
                process.start()
                started.append(process)
            for event in ready:
                self.assertTrue(event.wait(25), "owner contender not ready")
            start.set()
            for process in started:
                process.join(30)
                self.assertFalse(process.is_alive(), "owner contender hung")
            self.assertIn(sorted(process.exitcode for process in started),
                          ([0, 23], [0, 24]))
        finally:
            start.set()
            for process in started:
                if process.is_alive():
                    process.kill()
                    process.join(10)
                process.close()

    def _spawn(self, target, args, expected_exit):
        process = multiprocessing.get_context("spawn").Process(target=target, args=args)
        process.start()
        try:
            process.join(30)
            self.assertFalse(process.is_alive(), "settlement worker did not finish")
            self.assertEqual(process.exitcode, expected_exit)
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()

    def test_incurred_price_improved_predecessor_and_protected_posting(self):
        self._exercise_settlement("incurred_predecessor")

    def test_incurred_process_death_before_commit(self):
        self._exercise_settlement("incurred_precommit")

    def test_incurred_process_death_after_commit(self):
        self._exercise_settlement("incurred_postcommit")

    def test_incurred_competing_posting(self):
        self._exercise_settlement("incurred_competing")

    def test_incurred_wrong_successor_quarantines(self):
        self._exercise_settlement("incurred_wrong_successor")

    def test_incurred_loss_before_prearm_retains_obligation(self):
        self._exercise_settlement("incurred_initial_loss")

    def test_owner_pinned_incurred_predecessor_requires_dual_sticky_loss(self):
        self._exercise_settlement("incurred_dual_loss_evidence")

    def test_owner_pinned_incurred_predecessor_rejects_v2_only_and_mismatch(self):
        self._exercise_settlement("incurred_dual_loss_mismatch")

    def test_owner_pinned_incurred_posts_once_under_dual_loss(self):
        self._exercise_settlement("incurred_dual_loss_post")

    def test_owner_pinned_incurred_preserves_persisted_book_halt(self):
        self._exercise_settlement("incurred_dual_loss_book_halted")

    def test_owner_pinned_halted_incurred_process_death_before_commit(self):
        self._exercise_settlement("incurred_dual_loss_precommit", persisted_book_halt=True)

    def test_owner_pinned_halted_incurred_process_death_after_commit(self):
        self._exercise_settlement("incurred_dual_loss_postcommit", persisted_book_halt=True)

    def test_owner_pinned_halted_incurred_wrong_successor_quarantines(self):
        self._exercise_settlement("incurred_dual_loss_wrong_successor", persisted_book_halt=True)

    def test_owner_pinned_incurred_competing_posting(self):
        self._exercise_settlement("incurred_dual_loss_competing")

    def test_owner_pinned_incurred_wrong_successor_quarantines(self):
        self._exercise_settlement("incurred_dual_loss_wrong_successor")

    def test_owner_pinned_incurred_process_death_before_commit(self):
        self._exercise_settlement("incurred_dual_loss_precommit")

    def test_owner_pinned_incurred_process_death_after_commit(self):
        self._exercise_settlement("incurred_dual_loss_postcommit")

    def test_incurred_loss_before_consumption_quarantines(self):
        self._exercise_settlement("incurred_preconsume_loss")

    def test_incurred_committed_successor_finalizes_with_sticky_loss(self):
        self._exercise_settlement("incurred_postcommit_loss")

    def test_positive_commit_and_readonly_recovery(self):
        self._exercise_settlement("normal")

    def test_sell_admission_unknown_observation_quarantines(self):
        self._exercise_settlement("sell_unknown")

    def test_sell_admission_negative_observation_latches_loss(self):
        self._exercise_settlement("sell_loss")

    def test_sell_admission_expiry_at_commit_quarantines(self):
        self._exercise_settlement("sell_expiry")

    def test_sell_admission_process_death_before_commit(self):
        self._exercise_settlement("sell_precommit")

    def test_sell_admission_process_death_after_commit(self):
        self._exercise_settlement("sell_postcommit")

    def test_full_sell_settlement_unknown_observation_quarantines(self):
        self._exercise_settlement("settlement_unknown")

    def test_full_sell_settlement_negative_observation_latches_loss(self):
        self._exercise_settlement("settlement_loss")

    def test_full_sell_settlement_expiry_at_commit_quarantines(self):
        self._exercise_settlement("settlement_expiry")

    def test_full_sell_settlement_process_death_before_commit(self):
        self._exercise_settlement("settlement_precommit")

    def test_full_sell_settlement_process_death_after_commit(self):
        self._exercise_settlement("settlement_postcommit")

    def test_process_death_before_financial_commit(self):
        self._exercise_settlement("precommit")

    def test_process_death_after_financial_commit(self):
        self._exercise_settlement("postcommit")

    def test_process_death_after_commit_with_sticky_loss(self):
        self._exercise_settlement("postcommit_loss")

    def test_process_death_after_consumption_before_commit(self):
        self._exercise_settlement("consumed")

    def test_independent_loss_before_fence_consumption(self):
        self._exercise_settlement("preconsume_loss")

    def test_competing_settlement_attempt(self):
        self._exercise_settlement("competing")

    def test_independent_loss_after_consume_before_registry_relock(self):
        self._exercise_settlement("postconsume_loss")

    def test_busy_loss_during_held_registry_lock_is_not_published(self):
        self._exercise_settlement("busy_loss")

    def test_classifier_contends_with_loss_and_stale_report_is_not_authority(self):
        self._exercise_settlement("classifier_busy")

    def _race_classifier(self, registry, recovery, pending):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=_pause_classifier,
                              args=(registry, recovery, pending, ready, release))
        process.start()
        try:
            self.assertTrue(ready.wait(25), "classifier did not reach locked read")
            with self.assertRaises(sqlite3.OperationalError) as error:
                _publish_loss(registry, **IDENTITY, token="classifier-loss")
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            release.set()
            process.join(30)
            self.assertFalse(process.is_alive(), "classifier did not finish")
            self.assertEqual(process.exitcode, 0)
        finally:
            release.set()
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()
        # Explicit test-driver retry only. This does NOT prove that a
        # runtime loss monitor persists or retries an unpublished LOSS.
        _publish_loss(registry, **IDENTITY, token="classifier-loss")
        stale = dict(recovery)
        recovery["required_loss"] = "classifier-loss"
        with self.assertRaises(ValueError):
            _classify_pinned_first_buy_settlement(registry, **stale)
        with self.assertRaises(ValueError):
            _recover_pinned_first_buy_settlement(
                registry, **dict(recovery, required_loss="wrong-loss"))

    def _race_after_consumption(self, registry, call, pending, locked):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=_pause_after_consumption,
                              args=(registry, call, ready, release, locked))
        process.start()
        try:
            self.assertTrue(ready.wait(25), "worker did not durably consume")
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            if locked:
                # A real separate writer cannot publish while the fence
                # holds BEGIN IMMEDIATE. Busy is not durable LOSS evidence.
                with self.assertRaises(sqlite3.OperationalError) as error:
                    _publish_loss(registry, **IDENTITY, token="busy-loss")
                self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            else:
                _publish_loss(registry, **IDENTITY, token="loss-after-consume")
                pending = pending[:5] + ("loss-after-consume",) + pending[6:]
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            release.set()
            process.join(30)
            self.assertFalse(process.is_alive(), "settlement worker did not finish")
            self.assertEqual(process.exitcode, 0)
        finally:
            release.set()
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()
        return pending

    def _race_at_fence(self, registry, call, pending, expect_loss,
                       post=_settle_pinned_first_buy):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=_pause_at_fence,
                              args=(registry, call, ready, release, expect_loss, post))
        process.start()
        try:
            self.assertTrue(ready.wait(25), "worker did not reach fence")
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            if expect_loss:
                _publish_loss(registry, **IDENTITY, token="loss-before-consume")
                pending = pending[:5] + ("loss-before-consume",) + pending[6:]
            else:
                # Independent parent process attempts the same exact request
                # while the first process owns the provisional financial writes.
                with self.assertRaises(ValueError):
                    post(registry, **call)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            release.set()
            process.join(30)
            self.assertFalse(process.is_alive(), "settlement worker did not finish")
            self.assertEqual(process.exitcode, 0)
        finally:
            release.set()
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()
        return pending

    def _assert_classification(self, registry, recovery, status, expected_registry):
        store = recovery["expected_row"][6]
        with closing(sqlite3.connect(store)) as db:
            before = tuple(db.iterdump())
        self.assertEqual(_classify_pinned_first_buy_settlement(
            registry, **recovery), (status, expected_registry))
        # Independent pins are mandatory; a different LOSS token or
        # successor digest must not be accepted, even on replay.
        # The wrong-successor fixture itself uses an all-zero expected pin.
        # A negative control must differ from both the supplied successor
        # and the prior commitment, regardless of the selected scenario.
        other_successor = next(digit * 64 for digit in "012"
                               if digit * 64 not in (recovery["expected"],
                                                     recovery["expected_row"][10]))
        for change in (dict(required_loss="wrong-loss"),
                       dict(expected=other_successor),
                       dict(expected_row=recovery["expected_row"][:8]
                            + (recovery["expected_row"][8] + 1,)
                            + recovery["expected_row"][9:])):
            with self.assertRaises((ValueError, RuntimeError)):
                _classify_pinned_first_buy_settlement(
                    registry, **dict(recovery, **change))
        if status != "QUARANTINED_PREDECESSOR":
            with self.assertRaises(ValueError):
                _classify_pinned_first_buy_settlement(
                    registry, **dict(recovery, trusted_request_digest="0"*64))
        with closing(sqlite3.connect(registry)) as db:
            self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                             expected_registry)
        with closing(sqlite3.connect(store)) as db:
            self.assertEqual(tuple(db.iterdump()), before)

    def _owner_loss_recovery(self, registry, authority, recovery, pending, final=None):
        import json
        from hashlib import sha256
        from alphora._owner_loss_settlement_recovery import (
            classify_owner_pinned_loss_settlement, finalize_owner_pinned_loss_successor,
        )

        def pin(path):
            info = path.stat()
            return [str(path), info.st_dev, info.st_ino]

        doc = dict(fixture="offline-first-settlement-loss-v1",
                   registry=pin(registry), authority=pin(authority),
                   row=list(recovery["expected_row"]), successor=recovery["expected"],
                   request=recovery["trusted_request_digest"],
                   loss=recovery["required_loss"])
        with tempfile.TemporaryDirectory() as trusted:
            root = Path(trusted)
            manifest, digest = root / "recovery.json", root / "recovery.sha256"

            def provision(value):
                raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
                manifest.write_bytes(raw)
                digest.write_bytes(sha256(raw).hexdigest().encode("ascii") + b"\n")
                return raw

            with self.assertRaises(ValueError):
                finalize_owner_pinned_loss_successor(trust_root=root)
            raw = provision(doc)
            manifest.write_bytes(raw + b" ")
            with self.assertRaises(ValueError):
                finalize_owner_pinned_loss_successor(trust_root=root)
            # Even an internally consistent owner envelope must name the
            # actual non-null sticky LOSS and exact committed successor.
            for wrong in (dict(loss=None), dict(loss="wrong-loss"),
                          dict(request="0"*64), dict(successor="0"*64)):
                provision(dict(doc, **wrong))
                with self.assertRaises(ValueError):
                    finalize_owner_pinned_loss_successor(trust_root=root)
                with closing(sqlite3.connect(registry)) as reg:
                    self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     pending)
            # Both paths must reject an unpinned or incorrect LOSS witness.
            for wrong in (dict(loss=None), dict(loss="wrong-loss")):
                provision(dict(doc, **wrong))
                with self.assertRaises(ValueError):
                    classify_owner_pinned_loss_settlement(trust_root=root)
            if final is not None:
                for wrong in (dict(request="0"*64), dict(successor="0"*64)):
                    provision(dict(doc, **wrong))
                    with self.assertRaises(ValueError):
                        classify_owner_pinned_loss_settlement(trust_root=root)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         pending)
            provision(doc)
            store = Path(recovery["expected_row"][6])
            with closing(sqlite3.connect(store)) as db:
                before = tuple(db.iterdump())
            expected_status = ("QUARANTINED_PREDECESSOR" if final is None
                               else "COMMITTED_SUCCESSOR_PENDING")
            self.assertEqual(classify_owner_pinned_loss_settlement(trust_root=root),
                             (expected_status, pending))
            # Exercise the installed status wrapper with the actual owner
            # classifier; substitute only the OS-provisioned path boundary.
            from unittest.mock import patch
            from alphora import _installed_loss_status as installed
            with patch.object(installed, "_configured_root", return_value=root):
                self.assertEqual(installed.read_installed_loss_status(),
                                 dict(scope="offline-first-settlement-loss-v1",
                                      status=expected_status, loss_verified=True,
                                      new_admission_allowed=False, retry_allowed=False))
            with closing(sqlite3.connect(registry)) as reg:
                self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                 pending)
            if final is None:
                with self.assertRaises(ValueError):
                    finalize_owner_pinned_loss_successor(trust_root=root)
                self.assertEqual(classify_owner_pinned_loss_settlement(trust_root=root),
                                 (expected_status, pending))
            else:
                self._spawn(_cold_owner_loss_recovery, (root, final), 0)
                self.assertEqual(finalize_owner_pinned_loss_successor(trust_root=root), final)
                self.assertEqual(classify_owner_pinned_loss_settlement(trust_root=root),
                                 ("FINALIZED_SUCCESSOR", final))
                with patch.object(installed, "_configured_root", return_value=root):
                    self.assertEqual(installed.read_installed_loss_status()["status"],
                                     "FINALIZED_SUCCESSOR")
                for wrong in (dict(request="0"*64), dict(successor="0"*64)):
                    provision(dict(doc, **wrong))
                    with self.assertRaises(ValueError):
                        classify_owner_pinned_loss_settlement(trust_root=root)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         final)
                provision(doc)
                with closing(sqlite3.connect(registry)) as reg:
                    self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     final)
            with closing(sqlite3.connect(store)) as db:
                self.assertEqual(tuple(db.iterdump()), before)

    def test_opening_valuation_from_settled_nonempty_book(self):
        self._exercise_settlement("opening_valuation")

    def test_prior_catalog_enrollment_is_quarantined_on_upgrade(self):
        """Emulate the exact parent V1 DDL at genesis, not a target downgrade.

        All subsequent fixture admission, settlement and registry receipts
        use the actual implementation. Only the fresh reference catalog
        factory is switched to represent the prior release. No migration.
        """
        from unittest.mock import patch
        from alphora import session_equity

        def legacy_genesis(*args, **kwargs):
            # The parent 5ad4411 used this exact V1 CREATE TABLE statement.
            # Scope the emulation to fresh genesis; actual V1 readback and
            # financial commitment checks run with the unpatched verifier.
            with patch.object(session_equity, "_ROLLOVER_SCHEMA_V2",
                              session_equity._ROLLOVER_SCHEMA_V1), patch.object(
                    session_equity.SessionEquityCheckpoint,
                    "_rollover_schema_version", return_value=1):
                return _create_financial_store(*args, **kwargs)

        with patch("alphora._financial_preflight._create_financial_store",
                   side_effect=legacy_genesis):
            self._exercise_settlement("legacy_upgrade",
                                      legacy_factory=legacy_genesis)

    def _check_settled_opening_valuation(self, db, catalog, *, liquidated=False):
        """Detached synthetic copy of actual posted state; no rollover authority."""
        from datetime import date, datetime, timezone
        import hashlib
        import json
        from zoneinfo import ZoneInfo
        from alphora._financial_transaction import _financial_write, FinancialTransactionError
        from alphora._session_opening_valuation import (
            OpeningMark, _inspect_common_owner_opening_locked)
        from alphora.research.session_calendar import VenueDay, inspect_session_calendar
        from alphora.session_equity import SessionEquityCheckpoint
        et = ZoneInfo("America/New_York")
        close = datetime(2026, 12, 16, 16, tzinfo=et)
        opening = datetime(2026, 12, 17, 9, 30, tzinfo=et)
        available = close - timedelta(days=1)
        days = (
            VenueDay(date(2026, 12, 16), "REGULAR",
                     close.replace(hour=9, minute=30), close, available),
            VenueDay(date(2026, 12, 17), "REGULAR", opening,
                     opening.replace(hour=16, minute=0), available),
        )
        calendar = inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[-1].day,
            source="synthetic", revision="1", license_claim="synthetic",
            as_of=available)
        checkpoint = SessionEquityCheckpoint(db)
        # Fixture-only final close on a detached copy of actual guarded
        # settlement: $94,999 cash + 100 x $50.01, or $100,498 cash after
        # the protected full SELL. Never modify the enrolled original.
        cash = "100498" if liquidated else "94999"
        close_equity = "100498" if liquidated else "100000"
        scenarios = ((None, "100498", "0"),) if liquidated else (
            ("100.01", "105000", "5000"), ("0.01", "95000", "-5000"))
        origin = hashlib.sha256(json.dumps({
            "domain": "alphora-order-origin-history-v1",
            "session_id": fixture.SESSION, "event_count": 0, "tip": "0" * 64,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
        snapshots = {"financial": lambda: tuple(db.iterdump())}
        verified = []
        with _financial_write(db, snapshots) as owner:
            owner.apply("financial", checkpoint._observe_in_transaction,
                session_id=fixture.SESSION, equity=D(close_equity),
                receipt=fixture.MARK, expected_revision=0,
                reconciled=True, marks_verified=True)
            prior = checkpoint._snapshot_in_transaction()
            commitment = _financial_state_commitment_locked(db, catalog)
            before = tuple(db.iterdump())
            for price, equity, gap in scenarios:
                with self.subTest(opening=equity):
                    mark_receipt = "d" * 64
                    utc = lambda t: t.astimezone(timezone.utc).isoformat()
                    payload = {
                        "domain": "alphora-paper-opening-valuation-v2",
                        "previous_session": fixture.SESSION,
                        "next_session": "2026-12-17",
                        "previous_revision": prior.revision,
                        "previous_opening_receipt": prior.opening_receipt,
                        "previous_mark_receipt": prior.last_mark_receipt,
                        "previous_opening_equity": "100000",
                        "previous_close_equity": close_equity,
                        "policy_receipt": prior.policy_receipt,
                        "predecessor_financial_receipt": commitment,
                        "calendar_receipt": calendar.sha256, "venue": "XNYS",
                        "previous_close_at": utc(close), "opening_at": utc(opening),
                        "final_mark_received_at": utc(close), "decision_cutoff": utc(opening),
                        "cash": cash,
                        "positions": [] if liquidated else [
                            ["SPY", 100, price, mark_receipt, utc(opening)]],
                        "opening_equity": equity,
                    }
                    if not liquidated:
                        payload["domain"] = "alphora-paper-opening-valuation-v3"
                        payload["closing_positions"] = [
                            ["SPY", 100, "50.01", fixture.MARK, utc(close)]]
                    evidence = hashlib.sha256(json.dumps(
                        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
                    ).encode("ascii")).hexdigest()
                    args = dict(expected_catalog=catalog, previous_session=fixture.SESSION,
                        venue_config=fixture.CONFIG, settled_policy_revision="r1",
                        predecessor_financial_receipt=commitment, origin_history_pin=(0, origin),
                        next_session="2026-12-17",
                        calendar=calendar, expected_calendar_sha256=calendar.sha256,
                        expected_venue_mic="XNYS", final_mark_at=close,
                        final_mark_received_at=close, opening_at=opening,
                        decision_cutoff=opening, marks=() if liquidated else (OpeningMark(
                            "SPY", D(price), opening, mark_receipt, opening),),
                        closing_marks=() if liquidated else (OpeningMark(
                            "SPY", D("50.01"), close, fixture.MARK, close),),
                        expected_revision=prior.revision, expected_evidence_receipt=evidence)
                    result = _inspect_common_owner_opening_locked(db, owner=owner, **args)
                    self.assertEqual((result.opening_equity, result.overnight_change),
                                     (D(equity), D(gap)))
                    self.assertEqual(_inspect_common_owner_opening_locked(
                        db, owner=owner, **args), result)
                    self.assertEqual(tuple(db.iterdump()), before)
                    verified.append((args, result))
        # A verified populated valuation must not make the legacy
        # checkpoint mutation path an operational rollover authority.
        # Exercise the actual mutation primitive, including caught failure
        # poisoning, for both overnight directions.
        for evidence_args, valuation in verified:
            with self.subTest(contained_opening=valuation.opening_equity):
                with self.assertRaisesRegex(FinancialTransactionError,
                                            "FINANCIAL_TRANSACTION_UNUSABLE"):
                    with _financial_write(db, snapshots) as owner:
                        self.assertEqual(_inspect_common_owner_opening_locked(
                            db, owner=owner, **evidence_args), valuation)
                        with self.assertRaisesRegex(
                                ValueError, "BOOK_ROLLOVER_REQUIRES_COMMON_OWNER"):
                            owner.apply("financial", checkpoint._rollover_in_transaction,
                                previous_session=fixture.SESSION,
                                next_session="2026-12-17",
                                opening_equity=valuation.opening_equity,
                                opening_receipt=valuation.evidence_receipt,
                                expected_revision=prior.revision, reconciled=True,
                                zero_pending=True, verified_calendar=True)
                self.assertEqual(tuple(db.iterdump()), before)
                self.assertEqual(checkpoint.snapshot(), prior)
        if not liquidated:
            with self.assertRaises(ValueError):
                with _financial_write(db, snapshots) as owner:
                    _inspect_common_owner_opening_locked(db, owner=owner, **dict(args, marks=()))
            self.assertEqual(tuple(db.iterdump()), before)
        # Persist a safe but stale closing observation on this detached
        # copy, then independently re-pin both the store and valuation.
        # Neither a cash-only nor retained-position book can contradict
        # the reconciled cash and independently pinned closing marks.
        stale_equity = "100000" if liquidated else "101000"
        with _financial_write(db, snapshots) as owner:
            owner.apply("financial", checkpoint._observe_in_transaction,
                session_id=fixture.SESSION, equity=D(stale_equity),
                receipt="e" * 64, expected_revision=prior.revision,
                reconciled=True, marks_verified=True)
            stale = checkpoint._snapshot_in_transaction()
            stale_commitment = _financial_state_commitment_locked(db, catalog)
        stale_payload = dict(payload, previous_revision=stale.revision,
            previous_mark_receipt=stale.last_mark_receipt,
            previous_close_equity=stale_equity,
            predecessor_financial_receipt=stale_commitment)
        stale_digest = hashlib.sha256(json.dumps(
            stale_payload, sort_keys=True, separators=(",", ":"),
            ensure_ascii=True).encode("ascii")).hexdigest()
        stale_args = dict(args, expected_revision=stale.revision,
            predecessor_financial_receipt=stale_commitment,
            expected_evidence_receipt=stale_digest)
        stale_before = tuple(db.iterdump())
        with self.assertRaisesRegex(FinancialTransactionError,
                                    "FINANCIAL_TRANSACTION_UNUSABLE"):
            with _financial_write(db, snapshots) as owner:
                with self.assertRaisesRegex(ValueError,
                                            "OPENING_FLAT_BOOK_CLOSE_MISMATCH" if liquidated
                                            else "OPENING_CLOSE_EQUITY_MISMATCH"):
                    _inspect_common_owner_opening_locked(db, owner=owner, **stale_args)
        self.assertEqual(tuple(db.iterdump()), stale_before)
        self.assertEqual(checkpoint.snapshot(), stale)

    def _exercise_settlement(self, mode, *, persisted_book_halt=False,
                             legacy_factory=None):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store, reference = root / "financial.db", root / "reference.db"
                genesis = dict(GENESIS, capacity_bearing=True)
                (legacy_factory or _create_financial_store)(store, **genesis)
                catalog = _reference_financial_catalog(**genesis)
                now = fixture.NOW + timedelta(seconds=1)
                fill = FillView("fill-1", fixture.OID, 100,
                                D(49) if mode.startswith("incurred_") else D(50),
                                D(1), now)
                scope = ("portfolio", "authority", "epoch", fixture.SESSION, "r1")
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                    reservation = dict(
                        revision=0, session=fixture.SESSION, policy="r1",
                        order=fixture.OID, attempt="attempt", shares=100,
                        other_receipts=1, other_rows=50, other_bytes=100000,
                        max_cell=1024, admission_digest="a"*64)
                    admission = _capacity_request_digest(
                        **IDENTITY, prior=prior, operation="admit", **reservation)
                    parts = fixture.components(db)
                    reads, tables = _local_settlement_scope(*parts)
                    # Fixture only: stage the exact pre-existing financial
                    # admission on the target, not a runtime authorization.
                    from alphora.session_equity import SessionEquityCheckpoint
                    from alphora._financial_preflight import _checkpoint_evidence_locked
                    checkpoint = SessionEquityCheckpoint(db)
                    reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
                    tables["session_checkpoint"] = (
                        "session_equity_checkpoint", "session_equity_marks",
                        "session_equity_halt_events")
                    reads["operation_receipt"] = lambda: _receipt_history_locked(db, catalog)
                    tables["operation_receipt"] = ("financial_operation_receipts_v1",)
                    reads["capacity_reservation"] = lambda: _capacity_history_locked(db, catalog)
                    tables["capacity_reservation"] = ("financial_capacity_reservations_v1",)
                    with _scoped_financial_write(
                            db, reads, tables, capacity_catalog=catalog,
                            capacity_admission_pins=((), ((1, admission),))) as tx:
                        tx.apply("operation_receipt", partial(
                            _append_receipt_locked, db, catalog, **IDENTITY,
                            revision=0, prior=prior, operation="admit",
                            request_digest=admission))
                        tx.apply("capacity_reservation", _append_capacity_reservation_locked,
                                 db, catalog, trusted_request_digest=admission, **reservation)
                        _, snapshot = fixture.admit(tx, parts)
                        self.assertEqual(snapshot.reserved_cash, D(5001))
                    predecessor = commitment(db, catalog)
                    prior_dump = tuple(db.iterdump())
                    pin = fixture.pin(db)
                    with closing(sqlite3.connect(reference)) as ref:
                        db.backup(ref)
                # Independently staged fixture successor in a distinct file.
                # Use the existing local primitives, not the new typed owner.
                with closing(fixture.connect(reference, journal)) as db:
                    book, ledger, venue = fixture.components(db)
                    db.execute("BEGIN IMMEDIATE")
                    ledger._mark_sent_locked(fixture.OID, now=now, require_dispatch_slot=True)
                    binding = venue.accept(event_id="accept", client_order_id=fixture.OID,
                                           session_id=fixture.SESSION, policy_revision="r1",
                                           symbol="SPY", side="BUY", quantity=100,
                                           limit_price=D(50), at=now)
                    view = ledger._order_row(fixture.OID)
                    ledger._transition(view, "ACKED", now, kind="ACKED",
                                       detail={"broker_order_id": binding.broker_order_id},
                                       broker_order_id=binding.broker_order_id, set_broker=True)
                    venue.terminate(binding, event_id="filled", kind="FILLED", at=now,
                                    fill=FillEvent("fill-1", binding.broker_order_id,
                                                   fixture.OID, "SPY", "BUY", 100, fill.price, D(1), now))
                    orders, fills, events = venue.snapshot()
                    source = (
                        (1, "accept", fixture.OID, "attempt", "ACCEPTED", None,
                         _hash(b"alphora-first-buy-acceptance-v1", (orders[0], events[0]))),
                        (2, "filled", fixture.OID, "attempt", "FILLED", "fill-1",
                         _hash(b"alphora-first-buy-fill-v1",
                               (orders[0], events[0], fills[0], events[1]))),
                    )
                    # Independently constructed witness must match the actual
                    # venue and durable reservation, not a caller-selected attempt.
                    from alphora._pinned_local_settlement import (
                        _require_reserved_venue_source_locked,
                    )
                    source_dump = tuple(db.iterdump())
                    _require_reserved_venue_source_locked(
                        db, venue, catalog, scope=scope, source=source,
                        quantities=(100, 100))
                    forged = tuple(row[:3] + ("other-attempt",) + row[4:]
                                   for row in source)
                    # A self-consistent new projection hash does not authenticate
                    # the fabricated predecessor against persisted reservations.
                    _project_source(scope=scope, source=forged)
                    for changed, qty in ((forged, (100, 100)),
                                         (source, (100, 99)),
                                         (source[:-1] + (source[-1][:-1] + ("f"*64,),),
                                          (100, 100))):
                        with self.assertRaisesRegex(ValueError, "PINNED_FIRST_SETTLEMENT_UNVERIFIED"):
                            _require_reserved_venue_source_locked(
                                db, venue, catalog, scope=scope, source=changed,
                                quantities=qty)
                    self.assertEqual(tuple(db.iterdump()), source_dump)
                    source_pin, _ = _project_source(scope=scope, source=source)
                    evidence = dict(scope=scope, revision=1, prior=predecessor,
                                    source=source, trusted_source_digest=source_pin,
                                    quantities=(100, 100))
                    capacity_pin, _ = _quantity_capacity_evidence(**evidence, prospective=())
                    evidence.update(trusted_capacity_digest=capacity_pin,
                                    trusted_admission_request=admission)
                    request = _first_full_buy_settlement_request_digest(
                        operation="settle", **evidence)
                    if mode.startswith("incurred_"):
                        from dataclasses import replace
                        from alphora._pinned_local_settlement import (
                            _incurred_first_buy_request_digest,
                            _require_incurred_first_buy_predecessor_locked,
                        )
                        # Fixture-only manual halt after the synthetic receipt
                        # is incurred, before independently pinning the predecessor.
                        halted_book = (persisted_book_halt or
                                       mode == "incurred_dual_loss_book_halted")
                        if halted_book:
                            book._persist_halt_in_transaction()
                        # The actual receipt-bearing predecessor differs from
                        # the earlier CREATED admission commitment.
                        existing = dict(evidence, prior=_financial_state_commitment_locked(db, catalog))
                        existing["trusted_capacity_digest"], _ = _quantity_capacity_evidence(
                            **{k: existing[k] for k in ("scope", "revision", "prior", "source",
                                                        "trusted_source_digest", "quantities")},
                            prospective=())
                        trusted = _incurred_first_buy_request_digest(**existing)
                        before = tuple(db.iterdump())
                        def check(pin=trusted, receipt=fill, pins=existing):
                            return _require_incurred_first_buy_predecessor_locked(
                                db, book, ledger, venue, catalog,
                                trusted_request_digest=pin, expected_receipt=receipt, **pins)
                        receipt, snapshot, reservations = check()
                        self.assertEqual(receipt, fill)
                        self.assertEqual(snapshot.reserved_cash, D(5001))
                        self.assertEqual(len(reservations), 1)
                        for wrong in (replace(fill, price=D(50)), replace(fill, fee=D(2)),
                                      replace(fill, fill_id="wrong-fill")):
                            with self.assertRaises(ValueError):
                                check(receipt=wrong)
                        with self.assertRaises(ValueError):
                            check(pin=request)
                        with self.assertRaises(ValueError):
                            check(pins=dict(existing, prior=predecessor))
                        self.assertEqual(tuple(db.iterdump()), before)
                        # Re-digest a fully consistent stale envelope so the
                        # rejection cannot be attributed to a mismatching pin.
                        stale = dict(existing, prior=predecessor)
                        stale["trusted_capacity_digest"], _ = _quantity_capacity_evidence(
                            **{k: stale[k] for k in ("scope", "revision", "prior", "source",
                                                      "trusted_source_digest", "quantities")},
                            prospective=())
                        stale_pin = _incurred_first_buy_request_digest(**stale)
                        self.assertNotEqual(stale_pin, trusted)
                        with self.assertRaises(ValueError):
                            check(pin=stale_pin, pins=stale)
                        self.assertEqual(tuple(db.iterdump()), before)
                        # Retain the incurred predecessor on the distinct target.
                        # Reference fixture then projects the successor without
                        # using the new protected owner.
                        db.commit()
                        with closing(fixture.connect(store, journal)) as target:
                            db.backup(target)
                        db.execute("BEGIN IMMEDIATE")
                        venue_before = venue.snapshot()
                        _append_receipt_locked(
                            db, catalog, **IDENTITY, revision=1,
                            prior=existing["prior"], operation="settle",
                            request_digest=trusted)
                        ledger._record_fill_locked(
                            fixture.OID, "fill-1", 100, D(49),
                            fee=D(1), occurred_at=now, now=now)
                        if halted_book:
                            # Ordinary checked fill is still denied. Project the
                            # independent expected successor by fixture-only SQL,
                            # never invoking the protected production posting path.
                            before_book = book._transaction_rows()
                            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                                book._record_checked_buy_fill_locked(
                                    fixture.OID, "fill-1", 100, D(49), fee=D(1),
                                    expected_order=("SPY", 100, D(50), D(48)))
                            self.assertEqual(book._transaction_rows(), before_book)
                            with self.assertRaisesRegex(ValueError, "INVALID_LOSS_RECONCILIATION_FENCE"):
                                book._record_checked_buy_fill_locked(
                                    fixture.OID, "fill-1", 100, D(49), fee=D(1),
                                    expected_order=("SPY", 100, D(50), D(48)),
                                    _loss_fence=object())
                            self.assertEqual(book._transaction_rows(), before_book)
                            db.execute("INSERT INTO hypothetical_fills(id,intent_id,qty,price,fee) "
                                       "VALUES(?,?,?,?,?)", ("fill-1", fixture.OID, 100, "49", "1"))
                            db.execute("UPDATE book_meta SET value='95099' WHERE key='cash'")
                            db.execute("UPDATE buy_intents SET filled=100, fees_paid='1', "
                                       "status='FILLED' WHERE id=?", (fixture.OID,))
                            self.assertTrue(book._snapshot().halted)
                        else:
                            book._record_checked_buy_fill_locked(
                                fixture.OID, "fill-1", 100, D(49), fee=D(1),
                                expected_order=("SPY", 100, D(50), D(48)))
                        _SettlementCursor(db)._append_locked(
                            _observed_rows(venue, fixture.SESSION, "r1")[0])
                        _seed_reference_first_fill_journal(db, venue)
                        successor = _financial_state_commitment_locked(db, catalog)
                        db.commit()
                        from alphora._pinned_local_settlement import (
                            _post_pinned_incurred_first_buy,
                        )
                        registry, authority = root / "registry.db", root / "authority.db"
                        with closing(sqlite3.connect(authority)) as auth:
                            auth.execute(_REGISTERED_DDL)
                            auth.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                            auth.commit()
                        stat = store.stat()
                        row = (1, "portfolio", "authority", str(authority), "epoch",
                               None, str(store), stat.st_dev, stat.st_ino, 1,
                               existing["prior"], None, None, 0)
                        with closing(sqlite3.connect(registry)) as reg:
                            reg.execute(_OPERATION_DDL)
                            reg.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
                            reg.commit()
                        call = dict(expected_row=row, expected_catalog=catalog,
                                    expected=successor, trusted_request_digest=trusted,
                                    checkpoint_pin=pin, venue_config=fixture.CONFIG,
                                    evidence=existing, fill=fill, now=now)
                        recovery = dict(expected_row=row, expected_catalog=catalog,
                                        expected=successor, trusted_request_digest=trusted,
                                        required_loss=None)
                        with closing(fixture.connect(store, journal)) as target:
                            incurred_dump = tuple(target.iterdump())
                        pending = row[:11] + ("settle", successor, 0)
                        if mode in ("incurred_dual_loss_evidence", "incurred_dual_loss_mismatch",
                                    "incurred_dual_loss_post", "incurred_dual_loss_wrong_successor",
                                    "incurred_dual_loss_precommit", "incurred_dual_loss_postcommit",
                                    "incurred_dual_loss_competing", "incurred_dual_loss_book_halted"):
                            from hashlib import sha256
                            from alphora._independent_veto_prepare import _prepare_registered_veto
                            from alphora._owner_loss_settlement_recovery import (
                                verify_owner_pinned_loss_incurred_predecessor,
                                _post_owner_pinned_loss_incurred,
                            )
                            # Keep independently pinned evidence outside the
                            # candidate database directory, as required by the owner reader.
                            with tempfile.TemporaryDirectory() as trusted_root:
                                trust = Path(trusted_root)
                                def file_pin(path):
                                    info = path.stat()
                                    return [str(path), info.st_dev, info.st_ino]
                                manifest = dict(fixture="offline-first-incurred-loss-v1",
                                                registry=file_pin(registry),
                                                authority=file_pin(authority), row=list(row),
                                                successor=successor, request=trusted,
                                                loss="incurred-dual-loss")
                                def provision(doc):
                                    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"),
                                                     ensure_ascii=True, allow_nan=False).encode("ascii")
                                    (trust / "recovery.json").write_bytes(raw)
                                    (trust / "recovery.sha256").write_text(
                                        sha256(raw).hexdigest() + "\n", encoding="ascii")
                                    for path in trust.iterdir():
                                        path.chmod(0o600)
                                def verify(**changes):
                                    return verify_owner_pinned_loss_incurred_predecessor(
                                        trust_root=trust, **dict(dict(evidence=existing, fill=fill), **changes))
                                def dumps():
                                    result = []
                                    for path in (store, authority, registry):
                                        with closing(sqlite3.connect(path)) as con:
                                            result.append(tuple(con.iterdump()))
                                    return result
                                provision(manifest)
                                original = dumps()
                                with self.assertRaises(ValueError):
                                    verify()  # neither authority has LOSS
                                self.assertEqual(dumps(), original)
                                if mode == "incurred_dual_loss_mismatch":
                                    _prepare_registered_veto(
                                        authority, portfolio="portfolio", authority="authority",
                                        minimum_generation=0, token=manifest["loss"])
                                    original = dumps()
                                    with self.assertRaises(ValueError):
                                        verify()  # V2-only LOSS is insufficient
                                    self.assertEqual(dumps(), original)
                                    _publish_loss(registry, **IDENTITY, token="different-registry-loss")
                                    original = dumps()
                                    for token in (manifest["loss"], "different-registry-loss"):
                                        provision(dict(manifest, loss=token))
                                        with self.assertRaises(ValueError):
                                            verify()  # neither token matches both stores
                                        self.assertEqual(dumps(), original)
                                    with closing(fixture.connect(store, journal)) as target:
                                        self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                        self.assertEqual(fixture.components(target)[0].snapshot().reserved_cash, D(5001))
                                        self.assertEqual(_SettlementCursor(target).snapshot(), ())
                                    continue
                                _publish_loss(registry, **IDENTITY, token=manifest["loss"])
                                original = dumps()
                                with self.assertRaises(ValueError):
                                    verify()  # V3-only LOSS is insufficient
                                self.assertEqual(dumps(), original)
                                _prepare_registered_veto(
                                    authority, portfolio="portfolio", authority="authority",
                                    minimum_generation=0, token=manifest["loss"])
                                original = dumps()
                                self.assertIsNone(verify())
                                self.assertIsNone(verify())
                                for wrong in (dict(fill=replace(fill, price=D(50))),
                                              dict(evidence=dict(existing, prior=predecessor))):
                                    with self.assertRaises(ValueError):
                                        verify(**wrong)
                                for change in (dict(loss="other-loss"), dict(request="0"*64),
                                               dict(fixture="offline-first-settlement-loss-v1")):
                                    provision(dict(manifest, **change))
                                    with self.assertRaises(ValueError):
                                        verify()
                                provision(manifest)
                                self.assertEqual(dumps(), original)
                                with closing(fixture.connect(store, journal)) as target:
                                    self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                    self.assertEqual(fixture.components(target)[0].snapshot().reserved_cash, D(5001))
                                    self.assertEqual(_SettlementCursor(target).snapshot(), ())
                                if mode in ("incurred_dual_loss_post", "incurred_dual_loss_wrong_successor",
                                            "incurred_dual_loss_precommit", "incurred_dual_loss_postcommit",
                                            "incurred_dual_loss_competing", "incurred_dual_loss_book_halted"):
                                    def post():
                                        return _post_owner_pinned_loss_incurred(
                                            trust_root=trust, evidence=existing, fill=fill)
                                    with self.assertRaises(ValueError):
                                        post()  # verification domain is not posting authority
                                    self.assertEqual(dumps(), original)
                                    post_manifest = dict(manifest, fixture="offline-first-incurred-loss-post-v1")
                                    if mode in ("incurred_dual_loss_precommit", "incurred_dual_loss_postcommit"):
                                        from alphora._owner_loss_settlement_recovery import (
                                            classify_owner_pinned_loss_settlement,
                                            finalize_owner_pinned_loss_successor,
                                        )
                                        provision(post_manifest)
                                        precommit = mode == "incurred_dual_loss_precommit"
                                        self._spawn(_die_during_owner_loss_post,
                                                    (trust, existing, fill,
                                                     "before_commit" if precommit else "after_commit"), 79)
                                        consumed = row[:5] + (manifest["loss"],) + row[6:11] + ("settle", successor, 1)
                                        with closing(sqlite3.connect(registry)) as reg:
                                            self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
                                        with closing(sqlite3.connect(authority)) as auth:
                                            self.assertEqual(auth.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                                             (1, "PENDING", manifest["loss"]))
                                        after_cut = dumps()
                                        with self.assertRaises(ValueError):
                                            post()
                                        self.assertEqual(dumps(), after_cut)
                                        provision(dict(manifest, fixture="offline-first-settlement-loss-v1"))
                                        expected_status = ("QUARANTINED_PREDECESSOR" if precommit
                                                           else "COMMITTED_SUCCESSOR_PENDING")
                                        self.assertEqual(classify_owner_pinned_loss_settlement(trust_root=trust),
                                                         (expected_status, consumed))
                                        self.assertEqual(dumps(), after_cut)
                                        with closing(fixture.connect(store, journal)) as target:
                                            state = fixture.components(target)[0].snapshot()
                                            self.assertEqual(state.halted, halted_book)
                                            self.assertEqual(target.execute(
                                                "SELECT value FROM book_meta WHERE key='halted'").fetchone(),
                                                ("1" if halted_book else "0",))
                                            self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                                            if precommit:
                                                self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                                self.assertEqual(state.reserved_cash, D(5001))
                                                self.assertEqual(_SettlementCursor(target).snapshot(), ())
                                            else:
                                                self.assertEqual(commitment(target, catalog), successor)
                                                self.assertEqual((state.cash, state.reserved_cash), (D(95099), D(0)))
                                                self.assertEqual(len(_SettlementCursor(target).snapshot()), 1)
                                                self.assertEqual(target.execute("SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
                                        if precommit:
                                            with self.assertRaises(ValueError):
                                                finalize_owner_pinned_loss_successor(trust_root=trust)
                                            self.assertEqual(dumps(), after_cut)
                                        else:
                                            expected_final = row[:5] + (manifest["loss"],) + row[6:9] + (2, successor, None, None, 0)
                                            self._spawn(_cold_owner_loss_recovery, (trust, expected_final), 0)
                                            self.assertEqual(classify_owner_pinned_loss_settlement(trust_root=trust),
                                                             ("FINALIZED_SUCCESSOR", expected_final))
                                            after_final = dumps()
                                            self.assertEqual(after_final[:2], after_cut[:2])
                                            with closing(fixture.connect(store, journal)) as target:
                                                self.assertEqual(fixture.components(target)[0].snapshot().halted,
                                                                 halted_book)
                                                self.assertEqual(target.execute(
                                                    "SELECT value FROM book_meta WHERE key='halted'").fetchone(),
                                                    ("1" if halted_book else "0",))
                                            self.assertEqual(finalize_owner_pinned_loss_successor(trust_root=trust), expected_final)
                                            self.assertEqual(dumps(), after_final)
                                    elif mode == "incurred_dual_loss_wrong_successor":
                                        wrong = "0"*64
                                        self.assertNotIn(wrong, (existing["prior"], successor))
                                        provision(dict(post_manifest, successor=wrong))
                                        with self.assertRaises(ValueError):
                                            post()
                                        with closing(fixture.connect(store, journal)) as target:
                                            self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                        consumed = row[:5] + (manifest["loss"],) + row[6:11] + ("settle", wrong, 1)
                                        with closing(sqlite3.connect(registry)) as reg:
                                            self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
                                        provision(post_manifest)
                                        with self.assertRaises(ValueError):
                                            post()  # never retry a consumed attempt
                                        with closing(fixture.connect(store, journal)) as target:
                                            self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                            self.assertEqual(fixture.components(target)[0].snapshot().halted,
                                                             halted_book)
                                        with closing(sqlite3.connect(authority)) as auth:
                                            self.assertEqual(auth.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                                             (1, "PENDING", manifest["loss"]))
                                        with closing(sqlite3.connect(registry)) as reg:
                                            self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
                                    elif mode == "incurred_dual_loss_competing":
                                        # A valid posting domain with inconsistent pins must
                                        # not consume the attempt before genuine contention.
                                        for change in (dict(loss="wrong-posting-loss"),
                                                       dict(request="0"*64)):
                                            provision(dict(post_manifest, **change))
                                            with self.assertRaises(ValueError):
                                                post()
                                            self.assertEqual(dumps(), original)
                                        provision(post_manifest)
                                        self._race_owner_loss_post(trust, existing, fill)
                                        expected_final = row[:5] + (manifest["loss"],) + row[6:9] + (2, successor, None, None, 0)
                                        with closing(sqlite3.connect(registry)) as reg:
                                            self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), expected_final)
                                        with closing(sqlite3.connect(authority)) as auth:
                                            self.assertEqual(auth.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                                             (1, "PENDING", manifest["loss"]))
                                        with closing(fixture.connect(store, journal)) as target:
                                            state = fixture.components(target)[0].snapshot()
                                            self.assertEqual(commitment(target, catalog), successor)
                                            self.assertEqual((state.cash, state.reserved_cash), (D(95099), D(0)))
                                            self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                                            self.assertEqual(len(_SettlementCursor(target).snapshot()), 1)
                                            self.assertEqual(target.execute("SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
                                        after = dumps()
                                        with self.assertRaises(ValueError):
                                            post()
                                        self.assertEqual(dumps(), after)
                                    else:
                                        provision(post_manifest)
                                        result, snapshot, final = post()
                                        self.assertEqual((result.status, result.filled), ("FILLED", 100))
                                        self.assertEqual((snapshot.cash, snapshot.reserved_cash), (D(95099), D(0)))
                                        self.assertEqual(snapshot.halted, halted_book)
                                        expected_final = row[:5] + (manifest["loss"],) + row[6:9] + (2, successor, None, None, 0)
                                        self.assertEqual(final, expected_final)
                                        after = dumps()
                                        with self.assertRaises(ValueError):
                                            post()
                                        self.assertEqual(dumps(), after)
                                        with closing(fixture.connect(store, journal)) as target:
                                            self.assertEqual(commitment(target, catalog), successor)
                                            self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                                            self.assertEqual(len(_SettlementCursor(target).snapshot()), 1)
                                            self.assertEqual(target.execute(
                                                "SELECT value FROM book_meta WHERE key='halted'").fetchone(),
                                                ("1" if halted_book else "0",))
                                        with closing(sqlite3.connect(authority)) as auth:
                                            self.assertEqual(auth.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                                             (1, "PENDING", manifest["loss"]))
                            continue
                        if mode == "incurred_initial_loss":
                            _publish_loss(registry, **IDENTITY, token="incurred-existing-loss")
                            loss_row = row[:5] + ("incurred-existing-loss",) + row[6:]
                            for _ in range(2):
                                with self.assertRaises(ValueError):
                                    _post_pinned_incurred_first_buy(registry, **call)
                            with closing(sqlite3.connect(registry)) as reg:
                                self.assertEqual(reg.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(), loss_row)
                            with closing(fixture.connect(store, journal)) as target:
                                self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                self.assertEqual(commitment(target, catalog), existing["prior"])
                                self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                                self.assertEqual(fixture.components(target)[0].snapshot().reserved_cash, D(5001))
                                self.assertEqual(len(_SettlementCursor(target).snapshot()), 0)
                            continue
                        if mode in ("incurred_precommit", "incurred_wrong_successor",
                                    "incurred_preconsume_loss"):
                            if mode == "incurred_preconsume_loss":
                                pending = self._race_at_fence(
                                    registry, call, pending, expect_loss=True,
                                    post=_post_pinned_incurred_first_buy)
                                recovery["required_loss"] = "loss-before-consume"
                            elif mode == "incurred_precommit":
                                self._spawn(_die_after_consumption,
                                            (registry, call, _post_pinned_incurred_first_buy), 79)
                                pending = pending[:13] + (1,)
                            else:
                                wrong = "0"*64
                                self.assertNotIn(wrong, (successor, existing["prior"]))
                                call["expected"] = recovery["expected"] = wrong
                                with self.assertRaises(ValueError):
                                    _post_pinned_incurred_first_buy(registry, **call)
                                pending = pending[:12] + (wrong, 0)
                            self._assert_classification(
                                registry, recovery, "QUARANTINED_PREDECESSOR", pending)
                            if mode == "incurred_preconsume_loss":
                                self._owner_loss_recovery(registry, authority, recovery, pending)
                            with self.assertRaises(ValueError):
                                _recover_pinned_first_buy_settlement(registry, **recovery)
                            with self.assertRaises(ValueError):
                                _post_pinned_incurred_first_buy(registry, **call)
                            with closing(sqlite3.connect(registry)) as reg:
                                self.assertEqual(reg.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(), pending)
                            with closing(fixture.connect(store, journal)) as target:
                                self.assertEqual(tuple(target.iterdump()), incurred_dump)
                                self.assertEqual(commitment(target, catalog), existing["prior"])
                                self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                                self.assertEqual(len(_SettlementCursor(target).snapshot()), 0)
                            continue
                        if mode in ("incurred_postcommit", "incurred_postcommit_loss"):
                            self._spawn(_die_at_settlement_cut,
                                        (registry, call, "_finalize_committed_operation",
                                         _post_pinned_incurred_first_buy), 79)
                            pending = pending[:13] + (1,)
                            with closing(fixture.connect(store, journal)) as target:
                                self.assertEqual(commitment(target, catalog), successor)
                                committed_dump = tuple(target.iterdump())
                            if mode == "incurred_postcommit_loss":
                                _publish_loss(registry, **IDENTITY, token="incurred-committed-loss")
                                pending = pending[:5] + ("incurred-committed-loss",) + pending[6:]
                                recovery["required_loss"] = "incurred-committed-loss"
                                # Classification pins the exact observed LOSS state;
                                # finalization's None means no external assertion,
                                # not an assertion of CLEAR. A wrong explicit token
                                # must fail without advancing the pending registry.
                                with self.assertRaises(ValueError):
                                    _classify_pinned_first_buy_settlement(
                                        registry, **dict(recovery, required_loss=None))
                                with self.assertRaises(ValueError):
                                    _recover_pinned_first_buy_settlement(
                                        registry, **dict(recovery, required_loss="wrong-loss"))
                                with closing(sqlite3.connect(registry)) as reg:
                                    self.assertEqual(reg.execute(
                                        "SELECT * FROM veto_registry_v3").fetchone(), pending)
                            self._assert_classification(
                                registry, recovery, "COMMITTED_SUCCESSOR_PENDING", pending)
                            final = row[:5] + (recovery["required_loss"],) + row[6:9] + (
                                2, successor, None, None, 0)
                            if mode == "incurred_postcommit_loss":
                                self._owner_loss_recovery(registry, authority, recovery, pending, final)
                            else:
                                self._spawn(_cold_settlement_recovery,
                                            (registry, recovery, final), 0)
                            with closing(fixture.connect(store, journal)) as target:
                                self.assertEqual(tuple(target.iterdump()), committed_dump)
                        elif mode == "incurred_competing":
                            self._race_at_fence(registry, call, pending, expect_loss=False,
                                                post=_post_pinned_incurred_first_buy)
                            final = row[:9] + (2, successor, None, None, 0)
                        else:
                            result, settled, final = _post_pinned_incurred_first_buy(registry, **call)
                            self.assertEqual((result.status, result.filled), ("FILLED", 100))
                        with closing(fixture.connect(store, journal)) as target:
                            settled = fixture.components(target)[0].snapshot()
                            self.assertEqual(target.execute(
                                "SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), final)
                        self.assertEqual((settled.cash, settled.reserved_cash,
                                          settled.available_cash), (D(95099), D(0), D(95099)))
                        self.assertEqual(settled.positions, (("SPY", 100, D(4901)),))
                        self.assertEqual(final[9:], (2, successor, None, None, 0))
                        with closing(fixture.connect(store, journal)) as target:
                            self.assertEqual(commitment(target, catalog), successor)
                            self.assertEqual(fixture.components(target)[2].snapshot(), venue_before)
                            self.assertEqual(len(_SettlementCursor(target).snapshot()), 1)
                            final_dump = tuple(target.iterdump())
                        with self.assertRaises(ValueError):
                            _post_pinned_incurred_first_buy(registry, **call)
                        self.assertEqual(_recover_pinned_first_buy_settlement(
                            registry, expected_row=row, expected_catalog=catalog,
                            expected=successor, trusted_request_digest=trusted,
                            required_loss=recovery["required_loss"]), final)
                        self._assert_classification(
                            registry, recovery, "FINALIZED_SUCCESSOR", final)
                        if mode == "incurred_postcommit_loss":
                            # An unasserted external token does not clear a
                            # durable LOSS or replay a committed settlement.
                            self.assertEqual(_recover_pinned_first_buy_settlement(
                                registry, **dict(recovery, required_loss=None)), final)
                            with closing(sqlite3.connect(registry)) as reg:
                                self.assertEqual(reg.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(), final)
                        with closing(fixture.connect(store, journal)) as target:
                            self.assertEqual(tuple(target.iterdump()), final_dump)
                        continue
                    _append_receipt_locked(db, catalog, **IDENTITY, revision=1,
                                           prior=predecessor, operation="settle",
                                           request_digest=request)
                    ledger._record_fill_locked(fixture.OID, "fill-1", 100, D(50),
                                               fee=D(1), occurred_at=now, now=now)
                    book._record_checked_buy_fill_locked(fixture.OID, "fill-1", 100, D(50),
                                                         fee=D(1),
                                                         expected_order=("SPY", 100, D(50), D(48)))
                    _SettlementCursor(db)._append_locked(
                        _observed_rows(venue, fixture.SESSION, "r1")[0])
                    _seed_reference_first_fill_journal(db, venue)
                    expected = _financial_state_commitment_locked(db, catalog)
                    db.execute("COMMIT")
                registry, authority = root / "registry.db", root / "authority.db"
                with closing(sqlite3.connect(authority)) as auth:
                    auth.execute(_REGISTERED_DDL)
                    auth.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                    auth.commit()
                stat = store.stat()
                row = (1, "portfolio", "authority", str(authority), "epoch",
                       None, str(store), stat.st_dev, stat.st_ino, 1,
                       predecessor, None, None, 0)
                with closing(sqlite3.connect(registry)) as db:
                    db.execute(_OPERATION_DDL)
                    db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
                    db.commit()
                call = dict(expected_row=row, expected_catalog=catalog, expected=expected,
                            trusted_request_digest=request, checkpoint_pin=pin,
                            venue_config=fixture.CONFIG, evidence=evidence, fill=fill, now=now)
                if mode == "legacy_upgrade":
                    from unittest.mock import patch
                    # Simulate the new binary against an enrolled V1
                    # predecessor before prearm. The old pin is authentic
                    # only within this synthetic fixture.
                    with closing(sqlite3.connect(authority)) as auth:
                        authority_before = tuple(auth.iterdump())
                    with patch("alphora._financial_preflight._create_financial_store",
                               _create_financial_store):
                        self.assertNotEqual(_reference_financial_catalog(**genesis),
                                            catalog)
                        with self.assertRaises(ValueError):
                            _settle_pinned_first_buy(registry, **call)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), predecessor)
                        self.assertEqual(tuple(db.iterdump()), prior_dump)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute(
                            "SELECT * FROM veto_registry_v3").fetchone(), row)
                    with closing(sqlite3.connect(authority)) as auth:
                        self.assertEqual(tuple(auth.iterdump()), authority_before)
                with self.assertRaises(ValueError):
                    _settle_pinned_first_buy(registry, **dict(call, trusted_request_digest="0"*64))
                recovery = dict(expected_row=row, expected_catalog=catalog,
                                expected=expected, trusted_request_digest=request,
                                required_loss=None)
                if mode in ("consumed", "preconsume_loss", "postconsume_loss"):
                    pending = row[:11] + ("settle", expected, 0)
                    if mode == "consumed":
                        self._spawn(_die_after_consumption, (registry, call), 79)
                        pending = pending[:13] + (1,)
                    elif mode == "preconsume_loss":
                        pending = self._race_at_fence(
                            registry, call, pending, expect_loss=True)
                        recovery["required_loss"] = "loss-before-consume"
                    else:
                        pending = self._race_after_consumption(
                            registry, call, pending[:13] + (1,), locked=False)
                        recovery["required_loss"] = "loss-after-consume"
                    # Neither a consumed attempt nor a sticky veto proves a
                    # financial commit. Preserve exact predecessor and quarantine.
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), predecessor)
                        self.assertEqual(tuple(db.iterdump()), prior_dump)
                        self.assertEqual(len(_SettlementCursor(db).snapshot()), 0)
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM order_fills").fetchone(), (0,))
                    self._assert_classification(
                        registry, recovery, "QUARANTINED_PREDECESSOR", pending)
                    with self.assertRaises(ValueError):
                        _recover_pinned_first_buy_settlement(registry, **recovery)
                    with self.assertRaises(ValueError):
                        _settle_pinned_first_buy(registry, **call)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         pending)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), prior_dump)
                    continue
                if mode == "precommit":
                    # SENT and local ACCEPTED are provisional; the process dies
                    # before ACK, with an open financial transaction.
                    self._spawn(_die_at_settlement_cut,
                                (registry, call, "_ack_locked"), 79)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), predecessor)
                        self.assertEqual(tuple(db.iterdump()), prior_dump)
                    with closing(sqlite3.connect(registry)) as db:
                        pending = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                    self.assertEqual(pending, row[:11] + ("settle", expected, 0))
                    self._assert_classification(
                        registry, recovery, "QUARANTINED_PREDECESSOR", pending)
                    with self.assertRaises(ValueError):
                        _recover_pinned_first_buy_settlement(registry, **recovery)
                    with self.assertRaises(ValueError):
                        _settle_pinned_first_buy(registry, **call)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         pending)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), prior_dump)
                    continue
                if mode in ("normal", "opening_valuation", "legacy_upgrade",
                            "sell_unknown", "sell_loss", "sell_expiry",
                            "sell_precommit", "sell_postcommit",
                            "settlement_precommit", "settlement_postcommit",
                            "settlement_unknown", "settlement_loss", "settlement_expiry"):
                    result, state, final = _settle_pinned_first_buy(registry, **call)
                    self.assertEqual((result.status, result.filled), ("FILLED", 100))
                elif mode in ("competing", "busy_loss"):
                    if mode == "competing":
                        self._race_at_fence(
                            registry, call, row[:11] + ("settle", expected, 0),
                            expect_loss=False)
                    else:
                        self._race_after_consumption(
                            registry, call, row[:11] + ("settle", expected, 1),
                            locked=True)
                    final = row[:9] + (2, expected, None, None, 0)
                    with closing(fixture.connect(store, journal)) as db:
                        state = fixture.components(db)[0].snapshot()
                else:
                    # Actual process death after durable financial COMMIT, before
                    # the registry advances. No new financial mutation on recovery.
                    self._spawn(_die_at_settlement_cut,
                                (registry, call, "_finalize_committed_operation"), 79)
                    with closing(sqlite3.connect(registry)) as db:
                        pending = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                    self.assertEqual(pending, row[:11] + ("settle", expected, 1))
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), expected)
                        committed_dump = tuple(db.iterdump())
                    if mode == "classifier_busy":
                        # A busy classification must not mutate either store.
                        with closing(sqlite3.connect(registry)) as db:
                            db.execute("BEGIN IMMEDIATE")
                            with self.assertRaises(sqlite3.OperationalError) as error:
                                _classify_pinned_first_buy_settlement(registry, **recovery)
                            self.assertEqual(error.exception.sqlite_errorcode,
                                             sqlite3.SQLITE_BUSY)
                            self.assertEqual(db.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                            db.rollback()
                        self._race_classifier(registry, recovery, pending)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(tuple(db.iterdump()), committed_dump)
                    if mode == "postcommit_loss":
                        _publish_loss(registry, **IDENTITY, token="loss-after-settlement")
                        recovery["required_loss"] = "loss-after-settlement"
                        with self.assertRaises(ValueError):
                            _recover_pinned_first_buy_settlement(
                                registry, **dict(recovery, required_loss="wrong-loss"))
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                             pending[:5] + ("loss-after-settlement",) + pending[6:])
                    final = row[:5] + (recovery["required_loss"],) + row[6:9] + (
                        2, expected, None, None, 0)
                    self._assert_classification(
                        registry, recovery, "COMMITTED_SUCCESSOR_PENDING",
                        pending[:5] + (recovery["required_loss"],) + pending[6:])
                    self._spawn(_cold_settlement_recovery, (registry, recovery, final), 0)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), committed_dump)
                        state = fixture.components(db)[0].snapshot()
                self.assertEqual((state.cash, state.reserved_cash, state.available_cash),
                                 (D(94999), D(0), D(94999)))
                self.assertEqual(state.positions, (("SPY", 100, D(5001)),))
                self.assertEqual(final[9:], (2, expected, None, None, 0))
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), final)
                with closing(fixture.connect(store, journal)) as db:
                    self.assertEqual(commitment(db, catalog), expected)
                    self.assertEqual(len(_SettlementCursor(db).snapshot()), 1)
                    journal_rows = _SettlementCursor(db)._journal_snapshot()
                    self.assertEqual([(row[0], row[2], row[7]) for row in journal_rows],
                                     [(1, "ACCEPTED", None), (2, "FILLED", "fill-1")])
                    self.assertEqual(journal_rows[0][8], "0" * 64)
                    self.assertEqual(journal_rows[1][8], journal_rows[0][9])
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM order_fills").fetchone(), (1,))
                    self.assertEqual(fixture.pin(db), pin)
                    before = tuple(db.iterdump())
                    if mode == "normal":
                        # Real finalized fixture store, reopened with its real
                        # FK schema. Deliberate fault remains uncommitted and
                        # is rolled back before any subsequent recovery check.
                        from alphora._financial_transaction import FinancialTransactionError
                        from alphora._local_settlement_cursor import (
                            _verify_posted_ids, _require_replay_matches_book, _require_journal_prefix,
                        )
                        book, _, venue = fixture.components(db)
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            observed = _observed_rows(venue, fixture.SESSION, "r1")
                            cursor = _SettlementCursor(db)
                            self.assertEqual(_require_journal_prefix(cursor, venue, observed), journal_rows)
                            # Charge the persisted journal in the actual common-store
                            # commitment budget, not just in an isolated projection.
                            from unittest.mock import patch
                            from alphora import _financial_preflight as preflight
                            digest, count, size = preflight._financial_state_evidence_locked(db, catalog)
                            self.assertEqual(digest, expected)
                            db.execute("SAVEPOINT journal_capacity_probe")
                            try:
                                db.execute("DELETE FROM local_settlement_journal_v1")
                                omitted_digest, omitted_count, omitted_size = (
                                    preflight._financial_state_evidence_locked(db, catalog))
                                self.assertNotEqual(omitted_digest, digest)
                                self.assertEqual(count - omitted_count, len(journal_rows))
                                # Counts 0 and 2 have equal framing lengths.
                                self.assertEqual(size - omitted_size, sum(
                                    8 + len(preflight._commitment_row(row))
                                    for row in journal_rows))
                            finally:
                                db.execute("ROLLBACK TO journal_capacity_probe")
                                db.execute("RELEASE journal_capacity_probe")
                            with patch.object(preflight, "_COMMITMENT_MAX_ROWS", count), patch.object(
                                    preflight, "_COMMITMENT_MAX_ENCODED_BYTES", size):
                                self.assertEqual(preflight._require_financial_capacity_locked(
                                    db, catalog, additional_rows=0, additional_encoded_bytes=0),
                                    (digest, count, size))
                                for rows, encoded in ((1, 0), (0, 1)):
                                    with self.assertRaisesRegex(ValueError,
                                                                "FINANCIAL_COMMITMENT_BUDGET_EXCEEDED"):
                                        preflight._require_financial_capacity_locked(
                                            db, catalog, additional_rows=rows,
                                            additional_encoded_bytes=encoded)
                            # Recreate the incompatible pre-correction digest chain,
                            # including the successor's previous_digest, rather than
                            # merely corrupting one digest byte.
                            db.execute("SAVEPOINT legacy_journal_probe")
                            try:
                                orders, _, events = venue.snapshot()
                                order, = orders
                                prior = "0" * 64
                                for row, event in zip(journal_rows, events):
                                    fields = row[:8] + (prior,)
                                    payload = json.dumps((fields, order, event), ensure_ascii=True,
                                                         separators=(",", ":")).encode("ascii")
                                    old_digest = hashlib.sha256(
                                        b"alphora-settlement-journal-v1" + bytes((92, 48))
                                        + payload).hexdigest()
                                    db.execute("UPDATE local_settlement_journal_v1 "
                                               "SET previous_digest=?, digest=? WHERE sequence=?",
                                               (prior, old_digest, row[0]))
                                    prior = old_digest
                                self.assertNotEqual(
                                    preflight._financial_state_commitment_locked(db, catalog), digest)
                                with self.assertRaises(FinancialTransactionError):
                                    _require_journal_prefix(cursor, venue, observed)
                            finally:
                                db.execute("ROLLBACK TO legacy_journal_probe")
                                db.execute("RELEASE legacy_journal_probe")
                            self.assertEqual(_require_journal_prefix(cursor, venue, observed), journal_rows)
                            self.assertEqual(
                                preflight._financial_state_evidence_locked(db, catalog),
                                (digest, count, size))
                            db.execute("UPDATE local_settlement_journal_v1 SET origin_policy=? WHERE sequence=1",
                                       ("wrong-policy",))
                            with self.assertRaises(FinancialTransactionError):
                                _require_journal_prefix(cursor, venue, observed)
                            db.execute("UPDATE local_settlement_journal_v1 SET origin_policy=? WHERE sequence=1",
                                       (journal_rows[0][4],))
                            replay = _verify_posted_ids(cursor, observed)
                            snapshot = book._snapshot()
                            _require_replay_matches_book(replay, snapshot)
                            from dataclasses import replace
                            from decimal import Inexact, Rounded, localcontext
                            wrong_cash = replace(snapshot, cash=snapshot.cash + D("0.01"))
                            for precision in (3, 28, 80):
                                with localcontext() as context:
                                    context.prec = precision
                                    context.traps[Inexact] = context.traps[Rounded] = True
                                    _require_replay_matches_book(replay, snapshot)
                                    with self.assertRaisesRegex(
                                            FinancialTransactionError,
                                            "^LOCAL_SETTLEMENT_CURSOR_MISMATCH$"):
                                        _require_replay_matches_book(replay, wrong_cash)
                            replay.realized += D("0.01")
                            with self.assertRaises(FinancialTransactionError):
                                _require_replay_matches_book(replay, snapshot)
                            utc = now.astimezone(timezone.utc)
                            equivalent = utc.astimezone(timezone(timedelta(hours=-5))).isoformat()
                            db.execute("UPDATE order_fills SET occurred_at=? WHERE fill_id=?",
                                       (equivalent, "fill-1"))
                            _require_replay_matches_book(_verify_posted_ids(cursor, observed), snapshot)
                            for invalid in (
                                    (utc + timedelta(seconds=1)).isoformat(),
                                    utc.replace(tzinfo=None).isoformat(),
                                    utc.isoformat(timespec="microseconds").replace("+00:00", "9+00:00"),
                                    "not-a-time"):
                                with self.subTest(occurred_at=invalid):
                                    db.execute("UPDATE order_fills SET occurred_at=? WHERE fill_id=?",
                                               (invalid, "fill-1"))
                                    with self.assertRaises(FinancialTransactionError):
                                        _verify_posted_ids(cursor, observed)
                        finally:
                            db.execute("ROLLBACK")
                        self.assertEqual(tuple(db.iterdump()), before)
                        self.assertEqual(commitment(db, catalog), expected)
                with self.assertRaises(ValueError):
                    _settle_pinned_first_buy(registry, **call)
                self._assert_classification(
                    registry, recovery, "FINALIZED_SUCCESSOR", final)
                self.assertEqual(_recover_pinned_first_buy_settlement(
                    registry, **recovery), final)
                with closing(fixture.connect(store, journal)) as db:
                    self.assertEqual(tuple(db.iterdump()), before)
                if mode == "legacy_upgrade":
                    from unittest.mock import patch
                    from alphora._financial_preflight import (
                        _require_financial_snapshot_locked,
                    )
                    # Cold populated, finalized V1 state: a caller may
                    # neither infer the current V2 catalog from the target
                    # nor replace the independently retained V1 commitment.
                    with patch("alphora._financial_preflight._create_financial_store",
                               _create_financial_store):
                        current_catalog = _reference_financial_catalog(**genesis)
                        self.assertNotEqual(current_catalog, catalog)
                        with closing(sqlite3.connect(
                                store.as_uri() + "?mode=ro", uri=True,
                                isolation_level=None)) as db:
                            db.execute("PRAGMA query_only=ON")
                            db.execute("BEGIN")
                            _require_financial_snapshot_locked(
                                db, catalog, session_id=fixture.SESSION,
                                venue_config=fixture.CONFIG,
                                settled_policy_revision="r1")
                            self.assertEqual(_financial_state_commitment_locked(
                                db, catalog), expected)
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                                _require_financial_snapshot_locked(
                                    db, current_catalog, session_id=fixture.SESSION,
                                    venue_config=fixture.CONFIG,
                                    settled_policy_revision="r1")
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                                _financial_state_commitment_locked(db, current_catalog)
                            db.execute("ROLLBACK")
                            self.assertEqual(tuple(db.iterdump()), before)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute(
                            "SELECT * FROM veto_registry_v3").fetchone(), final)
                if mode in ("normal", "sell_unknown", "sell_loss", "sell_expiry",
                            "sell_precommit", "sell_postcommit",
                            "settlement_precommit", "settlement_postcommit",
                            "settlement_unknown", "settlement_loss", "settlement_expiry"):
                    # Actual protected first settlement, cold reopened. This
                    # is only a read-only gate, not a second posting.
                    from alphora._full_sell_admission_predecessor import (
                        _full_sell_admission_digest,
                        _require_full_sell_predecessor_locked,
                    )
                    args = dict(scope=scope, prior=expected, buy_order=fixture.OID,
                                sell_order="d"*64, attempt="sell-attempt",
                                operation="admit-sell", symbol="SPY", shares=100,
                                basis_cents=500100, admission_request=admission,
                                settlement_request=request, source=source,
                                limit_cents=5500, fee_cents=100)
                    with closing(fixture.connect(store, journal)) as db:
                        db.execute("BEGIN IMMEDIATE")
                        unchanged = tuple(db.iterdump())
                        try:
                            def check(fields, pin):
                                return _require_full_sell_predecessor_locked(
                                    db, catalog, venue_config=fixture.CONFIG,
                                    trusted_request_digest=pin, **fields)
                            pin = _full_sell_admission_digest(**args)
                            self.assertEqual(check(args, pin), ("SPY", 100, D("5001")))
                            for change in (dict(symbol="QQQ"), dict(basis_cents=500000),
                                           dict(shares=60), dict(shares=101),
                                           dict(prior="0"*64), dict(attempt="attempt"),
                                           dict(operation="settle"),
                                           dict(settlement_request="0"*64)):
                                invalid = dict(args, **change)
                                with self.subTest(change=change), self.assertRaises(ValueError):
                                    check(invalid, _full_sell_admission_digest(**invalid))
                                self.assertEqual(tuple(db.iterdump()), unchanged)
                            # A stale authentic pin cannot be reused with changed
                            # executable terms, including a one-cent difference.
                            for change in (dict(limit_cents=5501), dict(fee_cents=101),
                                           dict(sell_order="e"*64)):
                                invalid = dict(args, **change)
                                self.assertNotEqual(_full_sell_admission_digest(**invalid), pin)
                                with self.subTest(change=change), self.assertRaises(ValueError):
                                    check(invalid, pin)
                            # Even re-pinning cannot override the verified fixed fee.
                            for amount in (0, 99, 101):
                                invalid = dict(args, fee_cents=amount)
                                with self.subTest(fee=amount), self.assertRaises(ValueError):
                                    check(invalid, _full_sell_admission_digest(**invalid))
                            for change in (dict(sell_order="sell-next"), dict(limit_cents=True),
                                           dict(limit_cents=0), dict(limit_cents=5500.5),
                                           dict(fee_cents=-1), dict(fee_cents=True),
                                           dict(limit_cents=1, fee_cents=101)):
                                with self.subTest(change=change), self.assertRaises(ValueError):
                                    _full_sell_admission_digest(**dict(args, **change))
                            with self.assertRaises(ValueError):
                                check(args, "0"*64)
                            self.assertEqual(tuple(db.iterdump()), unchanged)
                        finally:
                            db.execute("ROLLBACK")
                if mode in ("normal", "sell_unknown", "sell_loss", "sell_expiry",
                            "sell_precommit", "sell_postcommit",
                            "settlement_precommit", "settlement_postcommit",
                            "settlement_unknown", "settlement_loss", "settlement_expiry"):
                    # Independently assemble the exact revision-3 successor
                    # in a separate fixture copy, not from the candidate write.
                    from time import monotonic_ns
                    from alphora._pinned_full_sell_admission import (
                        _admit_pinned_full_sell, _recover_pinned_full_sell_admission,
                    )
                    sell_reservation = dict(reservation, revision=2, order=args["sell_order"],
                                            attempt=args["attempt"], admission_digest=pin)
                    sell_request = _capacity_request_digest(
                        **IDENTITY, prior=expected, operation="admit-sell",
                        **sell_reservation)
                    sell_reference = root / "sell-reference.db"
                    sell_now = now + timedelta(seconds=1)
                    with closing(fixture.connect(store, journal)) as db:
                        with closing(sqlite3.connect(sell_reference)) as ref:
                            db.backup(ref)
                    with closing(fixture.connect(sell_reference, journal)) as db:
                        _, ledger, _ = fixture.components(db)
                        db.execute("BEGIN IMMEDIATE")
                        _append_receipt_locked(
                            db, catalog, **IDENTITY, revision=2, prior=expected,
                            operation="admit-sell", request_digest=sell_request)
                        _append_capacity_reservation_locked(
                            db, catalog, trusted_request_digest=sell_request,
                            **sell_reservation)
                        expected_order = ledger._create_locked(
                            args["sell_order"], symbol="SPY", side="SELL", qty=100,
                            limit_price=D(55), now=sell_now)
                        sell_expected = _financial_state_commitment_locked(db, catalog)
                        db.commit()
                    with closing(fixture.connect(store, journal)) as db:
                        checkpoint_pin = fixture.pin(db)
                    call = dict(expected_row=final, expected_catalog=catalog,
                                expected=sell_expected, trusted_request_digest=sell_request,
                                trusted_sell_digest=pin, checkpoint_pin=checkpoint_pin,
                                venue_config=fixture.CONFIG, request=args,
                                reservation=sell_reservation, now=sell_now,
                                observe=lambda scope: (scope, True),
                                observation_deadline_ns=monotonic_ns() + 120_000_000_000,
                                loss_token="sell-admission-loss")
                    # A stale pin must fail before any financial or registry write.
                    with self.assertRaises(ValueError):
                        _admit_pinned_full_sell(
                            registry, **dict(call, request=dict(args, limit_cents=5501)))
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), before)
                    # Already expired evidence must not prearm or call the observer.
                    from unittest.mock import Mock
                    expired_observer = Mock(side_effect=AssertionError("expired observer called"))
                    with self.assertRaises(ValueError):
                        _admit_pinned_full_sell(registry, **dict(
                            call, observe=expired_observer,
                            observation_deadline_ns=monotonic_ns() - 1))
                    expired_observer.assert_not_called()
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute(
                            "SELECT * FROM veto_registry_v3").fetchone(), final)
                    if mode in ("sell_unknown", "sell_loss"):
                        # Observe only after the durable pending transition, on
                        # independent fixtures so a negative result cannot be reset.
                        pending = final[:11] + ("admit-sell", None, 0)
                        observed = []
                        def reject(scope):
                            with closing(sqlite3.connect(registry)) as reg:
                                self.assertEqual(reg.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(), pending)
                            observed.append(scope)
                            if mode == "sell_loss":
                                return scope, False
                            return scope[:-1], True  # mismatched evidence is unknown
                        with self.assertRaises(ValueError):
                            _admit_pinned_full_sell(registry, **dict(call, observe=reject))
                        self.assertEqual(len(observed), 1)
                        if mode == "sell_loss":
                            pending = pending[:5] + (call["loss_token"],) + pending[6:]
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        with closing(sqlite3.connect(authority)) as auth:
                            authority_row = auth.execute(
                                "SELECT * FROM veto_prepare_v2").fetchone()
                            self.assertEqual(authority_row[-3:],
                                (1, "PENDING", call["loss_token"]) if mode == "sell_loss"
                                else (0, "CLEAR", None))
                        # Cold reopen and exact original request replay must not
                        # mutate the financial store or erase quarantine/LOSS.
                        with self.assertRaises(ValueError):
                            _admit_pinned_full_sell(registry, **call)
                        with self.assertRaises(ValueError):
                            _recover_pinned_full_sell_admission(
                                registry, expected_row=final, expected_catalog=catalog,
                                expected=sell_expected, trusted_request_digest=sell_request,
                                required_loss=call["loss_token"] if mode == "sell_loss" else None)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(tuple(db.iterdump()), before)
                            self.assertEqual(commitment(db, catalog), expected)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        continue
                    if mode in ("sell_expiry", "sell_precommit", "sell_postcommit"):
                        recovery = {k: call[k] for k in (
                            "expected_row", "expected_catalog", "expected",
                            "trusted_request_digest")}
                        if mode == "sell_expiry":
                            from unittest.mock import patch
                            original_hold = _StagedCommitFence.hold
                            cuts = []

                            @contextmanager
                            def expire_at_commit(fence, db):
                                with original_hold(fence, db):
                                    cuts.append(True)
                                    # Real fence has consumed the attempt; only
                                    # the clock changes at the final COMMIT check.
                                    with patch("time.monotonic_ns",
                                               return_value=call["observation_deadline_ns"]):
                                        yield

                            with patch.object(_StagedCommitFence, "hold", expire_at_commit):
                                with self.assertRaises(ValueError):
                                    _admit_pinned_full_sell(registry, **call)
                            self.assertEqual(cuts, [True])
                        else:
                            # Spawn cannot pickle the synthetic lambda. The
                            # child creates its own bounded observer and clock.
                            child_call = {k: v for k, v in call.items() if k != "observe"}
                            self._spawn(_die_at_sell_admission_cut,
                                        (registry, child_call, mode), 79)
                        pending = final[:11] + ("admit-sell", sell_expected, 1)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        with closing(fixture.connect(store, journal)) as db:
                            if mode == "sell_postcommit":
                                self.assertEqual(commitment(db, catalog), sell_expected)
                                self.assertEqual(fixture.components(db)[1]._order_row(
                                    args["sell_order"]), expected_order)
                            else:
                                self.assertEqual(commitment(db, catalog), expected)
                                self.assertEqual(tuple(db.iterdump()), before)
                            cut_dump = tuple(db.iterdump())
                        with self.assertRaises(ValueError):
                            _admit_pinned_full_sell(registry, **call)
                        if mode == "sell_postcommit":
                            recovered = _recover_pinned_full_sell_admission(
                                registry, **recovery, required_loss=None)
                            self.assertEqual(recovered[9:],
                                             (3, sell_expected, None, None, 0))
                            self.assertEqual(_recover_pinned_full_sell_admission(
                                registry, **recovery, required_loss=None), recovered)
                            expected_registry = recovered
                        else:
                            with self.assertRaises(ValueError):
                                _recover_pinned_full_sell_admission(
                                    registry, **recovery, required_loss=None)
                            expected_registry = pending
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(tuple(db.iterdump()), cut_dump)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), expected_registry)
                        continue
                    created, sell_final = _admit_pinned_full_sell(registry, **call)
                    self.assertEqual(created, expected_order)
                    self.assertEqual(sell_final[9:], (3, sell_expected, None, None, 0))
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), sell_expected)
                        book, ledger, venue = fixture.components(db)
                        self.assertEqual(book.snapshot(), state)
                        self.assertEqual(ledger._order_row(args["sell_order"]), created)
                        self.assertEqual(len(venue.snapshot()[0]), 1)
                        self.assertEqual(db.execute(
                            "SELECT COUNT(*) FROM financial_capacity_reservations_v1"
                        ).fetchone(), (2,))
                        sell_dump = tuple(db.iterdump())
                    # Same original authorization cannot append another obligation.
                    with self.assertRaises(ValueError):
                        _admit_pinned_full_sell(registry, **call)
                    recovery = {k: call[k] for k in ("expected_row", "expected_catalog",
                                                   "expected", "trusted_request_digest")}
                    self.assertEqual(_recover_pinned_full_sell_admission(
                        registry, **recovery, required_loss=None), sell_final)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), sell_dump)
                if mode in ("normal", "settlement_precommit", "settlement_postcommit",
                            "settlement_unknown", "settlement_loss", "settlement_expiry"):
                    # Independent reference copy, not a successor read from target.
                    from alphora._financial_capacity_reservation import (
                        _reserved_settlement_successor_digest,
                    )
                    from alphora._pinned_full_sell_settlement import (
                        _settle_pinned_full_sell, _recover_pinned_full_sell_settlement,
                    )
                    at = sell_now + timedelta(seconds=1)
                    sold = FillView("fill-2", args["sell_order"], 100, D(55), D(1), at)
                    with closing(fixture.connect(sell_reference, journal)) as db:
                        book, ledger, venue = fixture.components(db)
                        db.execute("BEGIN IMMEDIATE")
                        ledger._mark_sent_locked(args["sell_order"], now=at,
                                                 require_dispatch_slot=True)
                        binding = venue.accept(event_id="accept-sell",
                                               client_order_id=args["sell_order"],
                                               session_id=fixture.SESSION,
                                               policy_revision="r1", symbol="SPY",
                                               side="SELL", quantity=100,
                                               limit_price=D(55), at=at)
                        view = ledger._order_row(args["sell_order"])
                        ledger._transition(view, "ACKED", at, kind="ACKED",
                                           detail={"broker_order_id": binding.broker_order_id},
                                           broker_order_id=binding.broker_order_id, set_broker=True)
                        venue.terminate(binding, event_id="filled-sell", kind="FILLED", at=at,
                                        fill=FillEvent("fill-2", binding.broker_order_id,
                                                       args["sell_order"], "SPY", "SELL",
                                                       100, D(55), D(1), at))
                        orders, fills, events = venue.snapshot()
                        successor_source = source + (
                            (3, "accept-sell", args["sell_order"], args["attempt"],
                             "ACCEPTED", None,
                             _hash(b"alphora-first-buy-acceptance-v1",
                                   (orders[1], events[2]))),
                            (4, "filled-sell", args["sell_order"], args["attempt"],
                             "FILLED", "fill-2",
                             _hash(b"alphora-first-buy-fill-v1",
                                   (orders[1], events[2], fills[1], events[3]))),
                        )
                        def witness(rows, quantities, prospective):
                            source_pin, _ = _project_source(scope=scope, source=rows)
                            capacity_pin, _ = _quantity_capacity_evidence(
                                scope=scope, revision=3, prior=sell_expected, source=rows,
                                trusted_source_digest=source_pin, quantities=quantities,
                                prospective=prospective)
                            return (rows, quantities, prospective, source_pin, capacity_pin)
                        sell_evidence = dict(
                            scope=scope, revision=3, prior=sell_expected,
                            admission_pins=((1, admission), (3, sell_request)),
                            predecessor=witness(source, (100, 100),
                                                ((args["sell_order"], args["attempt"], 100),)),
                            successor=witness(successor_source, (100,) * 4, ()))
                        settlement_request = _reserved_settlement_successor_digest(**sell_evidence)
                        _append_receipt_locked(
                            db, catalog, **IDENTITY, revision=3, prior=sell_expected,
                            operation="settle-sell", request_digest=settlement_request)
                        ledger._record_fill_locked(args["sell_order"], "fill-2", 100, D(55),
                                                   fee=D(1), occurred_at=at, now=at)
                        book._record_checked_sell_fill_locked("fill-2", "SPY", 100, D(55),
                                                             fee=D(1))
                        cursor = _SettlementCursor(db)
                        cursor._append_locked(_observed_rows(venue, fixture.SESSION, "r1")[1])
                        previous = cursor._journal_snapshot()[-1][-1]
                        for event, settlement in zip(events[2:], ((None, None, None),
                                                     (fixture.SESSION, "r1", "fill-2"))):
                            fields = (event[0], event[1], event[3], fixture.SESSION, "r1",
                                      *settlement, previous)
                            payload = json.dumps((fields, orders[1], event), ensure_ascii=True,
                                                 separators=(",", ":")).encode("ascii")
                            digest = hashlib.sha256(
                                b"alphora-settlement-journal-v1" + bytes((0,)) + payload
                            ).hexdigest()
                            db.execute("INSERT INTO local_settlement_journal_v1 VALUES "
                                       "(?,?,?,?,?,?,?,?,?,?)", fields + (digest,))
                            previous = digest
                        successor_commitment = _financial_state_commitment_locked(db, catalog)
                        db.commit()
                    sell_call = dict(
                        expected_row=sell_final, expected_catalog=catalog,
                        expected=successor_commitment, trusted_request_digest=settlement_request,
                        checkpoint_pin=checkpoint_pin, venue_config=fixture.CONFIG,
                        evidence=sell_evidence, fill=sold, buy_fill=fill, now=at,
                        observe=lambda scope: (scope, True),
                        observation_deadline_ns=monotonic_ns() + 120_000_000_000,
                        loss_token="sell-settlement-loss")
                    with self.assertRaises(ValueError):
                        _settle_pinned_full_sell(registry, **dict(
                            sell_call, trusted_request_digest="0" * 64))
                    # Wrong request pin must not prearm the registry.
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute(
                            "SELECT * FROM veto_registry_v3").fetchone(), sell_final)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), sell_dump)
                    if mode in ("settlement_unknown", "settlement_loss", "settlement_expiry"):
                        recovery = {k: sell_call[k] for k in (
                            "expected_row", "expected_catalog", "expected",
                            "trusted_request_digest")}
                        if mode == "settlement_expiry":
                            from unittest.mock import patch
                            original_hold = _StagedCommitFence.hold
                            cuts = []

                            @contextmanager
                            def expire_at_commit(fence, db):
                                with original_hold(fence, db):
                                    cuts.append(True)
                                    with patch("time.monotonic_ns",
                                               return_value=sell_call["observation_deadline_ns"]):
                                        yield

                            with patch.object(_StagedCommitFence, "hold", expire_at_commit):
                                with self.assertRaises(ValueError):
                                    _settle_pinned_full_sell(registry, **sell_call)
                            self.assertEqual(cuts, [True])
                            pending = sell_final[:11] + ("settle-sell", successor_commitment, 1)
                        else:
                            pending = sell_final[:11] + ("settle-sell", None, 0)
                            observed = []

                            def reject(observation_scope):
                                with closing(sqlite3.connect(registry)) as reg:
                                    self.assertEqual(reg.execute(
                                        "SELECT * FROM veto_registry_v3").fetchone(), pending)
                                observed.append(observation_scope)
                                if mode == "settlement_loss":
                                    return observation_scope, False
                                return observation_scope[:-1], True

                            with self.assertRaises(ValueError):
                                _settle_pinned_full_sell(registry, **dict(sell_call, observe=reject))
                            self.assertEqual(len(observed), 1)
                            if mode == "settlement_loss":
                                pending = pending[:5] + (sell_call["loss_token"],) + pending[6:]
                        with closing(sqlite3.connect(authority)) as auth:
                            self.assertEqual(auth.execute(
                                "SELECT * FROM veto_prepare_v2").fetchone()[-3:],
                                (1, "PENDING", sell_call["loss_token"]) if mode == "settlement_loss"
                                else (0, "CLEAR", None))
                        with self.assertRaises(ValueError):
                            _settle_pinned_full_sell(registry, **sell_call)
                        with self.assertRaises(ValueError):
                            _recover_pinned_full_sell_settlement(
                                registry, **recovery,
                                required_loss=sell_call["loss_token"] if mode == "settlement_loss" else None)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(tuple(db.iterdump()), sell_dump)
                            self.assertEqual(commitment(db, catalog), sell_expected)
                            book, ledger, _ = fixture.components(db)
                            state = book.snapshot()
                            self.assertEqual(state.cash, D(94999))
                            self.assertEqual(state.realized_pnl, D(0))
                            self.assertEqual(ledger._order_row(args["sell_order"]).status, "CREATED")
                            self.assertEqual(len(_SettlementCursor(db).snapshot()), 1)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        continue
                    if mode in ("settlement_precommit", "settlement_postcommit"):
                        recovery = {k: sell_call[k] for k in (
                            "expected_row", "expected_catalog", "expected",
                            "trusted_request_digest")}
                        child_call = {k: v for k, v in sell_call.items() if k != "observe"}
                        self._spawn(_die_at_full_sell_settlement_cut,
                                    (registry, child_call, mode), 79)
                        pending = sell_final[:11] + ("settle-sell", successor_commitment, 1)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                        committed = mode == "settlement_postcommit"
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(commitment(db, catalog),
                                             successor_commitment if committed else sell_expected)
                            book, ledger, _ = fixture.components(db)
                            state = book.snapshot()
                            self.assertEqual(state.cash, D(100498) if committed else D(94999))
                            self.assertEqual(state.realized_pnl, D(498) if committed else D(0))
                            self.assertEqual(ledger._order_row(args["sell_order"]).status,
                                             "FILLED" if committed else "CREATED")
                            self.assertEqual(len(_SettlementCursor(db).snapshot()),
                                             2 if committed else 1)
                            self.assertEqual(len(_SettlementCursor(db)._journal_snapshot()),
                                             4 if committed else 2)
                            self.assertEqual(db.execute(
                                "SELECT COUNT(*) FROM order_fills").fetchone(),
                                (2 if committed else 1,))
                            cut_dump = tuple(db.iterdump())
                            if not committed:
                                self.assertEqual(cut_dump, sell_dump)
                        with self.assertRaises(ValueError):
                            _settle_pinned_full_sell(registry, **sell_call)
                        if committed:
                            recovered = _recover_pinned_full_sell_settlement(
                                registry, **recovery, required_loss=None)
                            self.assertEqual(recovered[9:],
                                             (4, successor_commitment, None, None, 0))
                            self.assertEqual(_recover_pinned_full_sell_settlement(
                                registry, **recovery, required_loss=None), recovered)
                        else:
                            with self.assertRaises(ValueError):
                                _recover_pinned_full_sell_settlement(
                                    registry, **recovery, required_loss=None)
                            recovered = pending
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), recovered)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(tuple(db.iterdump()), cut_dump)
                        continue
                    result, snapshot, settled = _settle_pinned_full_sell(registry, **sell_call)
                    self.assertEqual(result.status, "FILLED")
                    self.assertEqual(snapshot.cash, D(100498))
                    self.assertEqual(snapshot.realized_pnl, D(498))
                    self.assertEqual(snapshot.positions, ())
                    self.assertEqual(settled[9:], (4, successor_commitment, None, None, 0))
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), successor_commitment)
                        self.assertEqual(fixture.components(db)[0].snapshot().realized_pnl, D(498))
                        fills = db.execute("SELECT fill_id,qty,price,fee FROM order_fills "
                                           "ORDER BY fill_id").fetchall()
                        self.assertEqual([(fid, qty, D(price), D(fee))
                                          for fid, qty, price, fee in fills],
                                         [("fill-1", 100, D(50), D(1)),
                                          ("fill-2", 100, D(55), D(1))])
                        self.assertEqual(len(_SettlementCursor(db).snapshot()), 2)
                        self.assertEqual(len(_SettlementCursor(db)._journal_snapshot()), 4)
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM financial_capacity_reservations_v1").fetchone(), (2,))
                        settled_dump = tuple(db.iterdump())
                    with self.assertRaises(ValueError):
                        _settle_pinned_full_sell(registry, **sell_call)
                    recovery = {k: sell_call[k] for k in ("expected_row", "expected_catalog",
                                                        "expected", "trusted_request_digest")}
                    self.assertEqual(_recover_pinned_full_sell_settlement(
                        registry, **recovery, required_loss=None), settled)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(tuple(db.iterdump()), settled_dump)
                        with closing(sqlite3.connect(root / "liquidated-opening.db",
                                                     isolation_level=None)) as copy:
                            db.backup(copy)
                            self.assertEqual(copy.execute(
                                "PRAGMA journal_mode=" + journal).fetchone()[0].upper(), journal)
                            copy.execute("PRAGMA foreign_keys=ON")
                            self._check_settled_opening_valuation(copy, catalog,
                                                                  liquidated=True)
                        self.assertEqual(tuple(db.iterdump()), settled_dump)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute(
                            "SELECT * FROM veto_registry_v3").fetchone(), settled)
                if mode == "opening_valuation":
                    with closing(fixture.connect(store, journal)) as original:
                        with closing(sqlite3.connect(root / "opening-copy.db", isolation_level=None)) as copy:
                            original.backup(copy)
                            self.assertEqual(copy.execute(
                                "PRAGMA journal_mode=" + journal).fetchone()[0].upper(), journal)
                            copy.execute("PRAGMA foreign_keys=ON")
                            self._check_settled_opening_valuation(copy, catalog)
                        self.assertEqual(tuple(original.iterdump()), before)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), final)
