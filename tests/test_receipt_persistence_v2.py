"""Actual SQLite V2 receipt storage; no operational owner/enrollment."""
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked
from alphora._financial_transaction import _financial_write, _reject_receipt_store
from alphora._financial_operation_registry import _StagedCommitFence
from alphora._receipt_persistence_v2 import (
    _RECEIPT_V2_DDL, _append_v2_observation_locked,
    _v2_history_locked, _v2_content_and_economics_locked,
    _reject_unsupported_receipt_catalog, _stage_v2_positive_observation_locked,
)
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.session_equity import SessionEquityCheckpoint


class ReceiptPersistenceV2Tests(unittest.TestCase):
    def test_checkpoint_and_receipt_share_transaction_and_cold_history(self):
        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                _create_financial_store(
                    path, session_id=session,
                    venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                    checkpoint_opening_receipt="a" * 64)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    # Explicit fixture installation only, not runtime migration.
                    db.execute(_RECEIPT_V2_DDL)
                    checkpoint = SessionEquityCheckpoint(db)
                    db.execute("BEGIN IMMEDIATE")
                    catalog = _catalog(db)
                    history = ()
                    full_prior = _financial_state_commitment_locked(db, catalog)
                    for n, mark in enumerate(("b" * 64, "c" * 64), 1):
                        prior, economic = _v2_content_and_economics_locked(db, catalog)
                        state = checkpoint._observe_in_transaction(
                            session_id=session, equity=D("99999") - n,
                            receipt=mark, expected_revision=n-1,
                            reconciled=True, marks_verified=True)
                        self.assertEqual(state.revision, n)
                        content, after_economic = _v2_content_and_economics_locked(db, catalog)
                        self.assertEqual(economic, after_economic)
                        row = _ReceiptV2(("portfolio", "authority", "epoch", session),
                                         0, 0, n, "observe-mark", "mark-" + str(n),
                                         "0" * 64, prior, content, economic, economic)
                        row = replace(row, request_digest=_request_digest_v2(row))
                        before_receipt = _financial_state_commitment_locked(db, catalog)
                        with self.assertRaises(ValueError):
                            _append_v2_observation_locked(
                                db, catalog, candidate=row, pinned_history=history,
                                pinned_content="f" * 64, pinned_economics=economic)
                        self.assertEqual(_v2_history_locked(db, catalog), history)
                        self.assertEqual(_append_v2_observation_locked(
                            db, catalog, candidate=row, pinned_history=history,
                            pinned_content=prior, pinned_economics=economic), row)
                        history += (row,)
                        self.assertNotEqual(_financial_state_commitment_locked(db, catalog),
                                            before_receipt)
                        self.assertEqual(_v2_content_and_economics_locked(db, catalog),
                                         (content, economic))
                    committed = _financial_state_commitment_locked(db, catalog)
                    self.assertNotEqual(committed, full_prior)
                    db.commit()
                    db.execute("BEGIN IMMEDIATE")
                    checkpoint._observe_in_transaction(
                        session_id=session, equity=D("98000"), receipt="d" * 64,
                        expected_revision=2, reconciled=True, marks_verified=True)
                    db.rollback()
                    with self.assertRaisesRegex(ValueError, "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                        _reject_receipt_store(db)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        with _financial_write(db, {"catalog": lambda: _catalog(db)}):
                            self.fail("unsupported receipt store reached generic owner")
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        checkpoint.observe(session_id=session, equity=D("98000"),
                                           receipt="d" * 64, expected_revision=2,
                                           reconciled=True, marks_verified=True)
                    self.assertEqual(checkpoint.snapshot().revision, 2)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        _reject_unsupported_receipt_catalog(catalog)
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        _StagedCommitFence(Path(tmp) / "registry.db",
                            portfolio="portfolio", authority="authority", epoch="epoch",
                            store=path, revision=2, prior=committed, operation="mark-3",
                            expected="e" * 64, expected_catalog=catalog)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_v2_history_locked(db, catalog), history)
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), committed)
                    self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction().revision, 2)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    db.rollback()

    def test_unknown_namespace_is_not_a_legacy_fixture(self):
        for name in ("financial_operation_receipts_v9",
                     "FINANCIAL_OPERATION_RECEIPTS_V2"):
            with self.subTest(name=name), closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE TABLE " + name + " (value TEXT)")
                with self.assertRaisesRegex(ValueError, "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                    _reject_receipt_store(db)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                    _reject_unsupported_receipt_catalog(_catalog(db))


    def test_stage_aborts_whole_owner_on_caught_failure(self):
        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "financial.db"
                _create_financial_store(
                    path, session_id=session,
                    venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                    checkpoint_opening_receipt="a" * 64)
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_RECEIPT_V2_DDL)
                    checkpoint = SessionEquityCheckpoint(db)
                    # Construct expected pins in a rolled-back fixture transaction.
                    db.execute("BEGIN IMMEDIATE")
                    catalog = _catalog(db)
                    original = _financial_state_commitment_locked(db, catalog)
                    initial = checkpoint._snapshot_in_transaction()
                    content, economics = _v2_content_and_economics_locked(db, catalog)
                    mark = dict(session_id=session, equity=D("99999"), receipt="b" * 64,
                                expected_revision=0, reconciled=True, marks_verified=True)
                    expected_state = checkpoint._observe_in_transaction(**mark)
                    successor, after_economics = _v2_content_and_economics_locked(db, catalog)
                    row = _ReceiptV2(("portfolio", "authority", "epoch", session),
                                     0, 0, 1, "observe-mark", "mark-1", "0" * 64,
                                     content, successor, economics, after_economics)
                    row = replace(row, request_digest=_request_digest_v2(row))
                    _append_v2_observation_locked(
                        db, catalog, candidate=row, pinned_history=(),
                        pinned_content=content, pinned_economics=economics)
                    expected = _financial_state_commitment_locked(db, catalog)
                    db.rollback()
                    before_dump = tuple(db.iterdump())

                    def stage(**overrides):
                        args = dict(candidate=row, pinned_full_prior=original,
                                    pinned_full_expected=expected, equity=mark["equity"],
                                    mark_receipt=mark["receipt"], expected_checkpoint_revision=0,
                                    reconciled=True, marks_verified=True)
                        args.update(overrides)
                        return _stage_v2_positive_observation_locked(db, catalog, **args)

                    def after_insert(*args, **kwargs):
                        _append_v2_observation_locked(*args, **kwargs)
                        raise RuntimeError("after insert")

                    target = "alphora._receipt_persistence_v2._append_v2_observation_locked"
                    for fault in ("before-insert", "after-insert", "wrong-full-pin", "loss"):
                        with self.subTest(fault=fault):
                            db.execute("BEGIN IMMEDIATE")
                            with self.assertRaises((RuntimeError, ValueError)):
                                if fault == "before-insert":
                                    with patch(target, side_effect=RuntimeError("before insert")):
                                        stage()
                                elif fault == "after-insert":
                                    with patch(target, side_effect=after_insert):
                                        stage()
                                elif fault == "wrong-full-pin":
                                    stage(pinned_full_expected="f" * 64)
                                else:
                                    stage(equity=D("98000"))
                            # A caught error cannot commit the checkpoint-only change.
                            self.assertFalse(db.in_transaction)
                            db.commit()
                            self.assertEqual(tuple(db.iterdump()), before_dump)
                            with closing(sqlite3.connect(path, isolation_level=None)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_v2_history_locked(cold, catalog), ())
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog),
                                                 original)
                                self.assertEqual(SessionEquityCheckpoint(cold)._snapshot_in_transaction(),
                                                 initial)
                                self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(),
                                                 [("ok",)])
                                cold.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(stage(), expected_state)
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(_financial_state_commitment_locked(db, catalog), expected)
                    self.assertEqual(_v2_history_locked(db, catalog), (row,))
                    db.rollback()  # A provisional stage has no commit authority.
                    self.assertEqual(tuple(db.iterdump()), before_dump)


    def test_v2_pinned_prearm_binds_actual_checkpoint_and_history(self):
        from time import monotonic_ns
        from alphora._financial_operation_registry import (
            _OPERATION_DDL, _prearm_pinned_operation, _prearm_pinned_v2_observation,
            _v2_pending_token, _stage_expected, _StagedCommitFence,
        )
        from alphora._independent_veto_prepare import _REGISTERED_DDL

        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            for scenario in ("current", "next", "stale-content", "stale-checkpoint",
                             "stale-policy", "wrong-scope", "stale-store",
                             "expired", "authority-loss"):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as tmp):
                    root = Path(tmp).resolve()
                    registry, authority, store = (root / n for n in
                        ("registry.db", "authority.db", "financial.db"))
                    _create_financial_store(
                        store, session_id=session,
                        venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                        checkpoint_opening_receipt="a" * 64)
                    revision = int(scenario == "next")
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute("PRAGMA foreign_keys=ON")
                        db.execute("PRAGMA recursive_triggers=ON")
                        db.execute("PRAGMA synchronous=FULL")
                        db.execute(_RECEIPT_V2_DDL)
                        db.execute("BEGIN IMMEDIATE")
                        catalog = _catalog(db)
                        checkpoint = SessionEquityCheckpoint(db)
                        scope = ("portfolio", "authority", "epoch", session)
                        if revision:
                            content, economics = _v2_content_and_economics_locked(db, catalog)
                            checkpoint._observe_in_transaction(
                                session_id=session, equity=D("99999"), receipt="b" * 64,
                                expected_revision=0, reconciled=True, marks_verified=True)
                            after, economic_after = _v2_content_and_economics_locked(db, catalog)
                            first = _ReceiptV2(scope, 0, 0, 1, "observe-mark", "mark-1",
                                "0" * 64, content, after, economics, economic_after)
                            first = replace(first, request_digest=_request_digest_v2(first))
                            _append_v2_observation_locked(
                                db, catalog, candidate=first, pinned_history=(),
                                pinned_content=content, pinned_economics=economics)
                            db.commit()
                            db.execute("BEGIN IMMEDIATE")
                        prior = _financial_state_commitment_locked(db, catalog)
                        content, economics = _v2_content_and_economics_locked(db, catalog)
                        state = checkpoint._snapshot_in_transaction()
                        checkpoint._observe_in_transaction(
                            session_id=session, equity=D("99997"), receipt="d" * 64,
                            expected_revision=revision, reconciled=True, marks_verified=True)
                        after, economic_after = _v2_content_and_economics_locked(db, catalog)
                        self.assertEqual(economics, economic_after)
                        candidate = _ReceiptV2(scope, 0, 0, revision + 1,
                            "observe-mark", "mark-" + str(revision + 1), "0" * 64,
                            content, after, economics, economic_after)
                        db.rollback()
                        if scenario == "stale-store":
                            db.execute("BEGIN IMMEDIATE")
                            checkpoint._observe_in_transaction(
                                session_id=session, equity=D("99998"), receipt="c" * 64,
                                expected_revision=0, reconciled=True, marks_verified=True)
                            db.commit()
                        before_dump = tuple(db.iterdump())
                    if scenario == "wrong-scope":
                        candidate = replace(candidate, scope=("other", "authority", "epoch", session))
                    if scenario == "stale-content":
                        candidate = replace(candidate, prior="f" * 64)
                    candidate = replace(candidate, request_digest=_request_digest_v2(candidate))
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        if scenario == "authority-loss":
                            db.execute("UPDATE veto_prepare_v2 SET generation=1, state='PENDING', token='loss'")
                        db.commit()
                    info = store.stat()
                    expected = (1, "portfolio", "authority", str(authority), "epoch",
                                None, str(store), info.st_dev, info.st_ino, revision,
                                prior, None, None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   expected)
                        db.commit()
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                        _prearm_pinned_operation(
                            registry, expected_row=expected, expected_catalog=catalog,
                            operation=candidate.instance)
                    args = dict(expected_row=expected, expected_catalog=catalog,
                                candidate=candidate,
                                expected_checkpoint_revision=revision + int(scenario == "stale-checkpoint"),
                                expected_policy_receipt="f" * 64 if scenario == "stale-policy" else state.policy_receipt,
                                deadline_ns=monotonic_ns() + (-1 if scenario == "expired" else 30_000_000_000),
                                require_terminal=False)
                    token = _v2_pending_token(
                        expected, catalog, candidate, args["expected_checkpoint_revision"],
                        args["expected_policy_receipt"], max(0, args["deadline_ns"]), require_terminal=False)
                    pending = expected[:11] + (token, None, 0)
                    if scenario == "current":
                        from unittest.mock import patch
                        with patch("alphora._receipt_transition_v2._MAX_HISTORY", 0):
                            with self.assertRaises(ValueError):
                                _prearm_pinned_v2_observation(registry, **args)
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), expected)
                    if scenario in ("current", "next"):
                        self.assertEqual(_prearm_pinned_v2_observation(registry, **args), pending)
                        altered = replace(candidate, expected="e" * 64)
                        altered = replace(altered, request_digest=_request_digest_v2(altered))
                        for replacement, cp, policy, deadline in (
                            (altered, revision, state.policy_receipt, args["deadline_ns"]),
                            (candidate, revision + 1, state.policy_receipt, args["deadline_ns"]),
                            (candidate, revision, "f" * 64, args["deadline_ns"]),
                            (candidate, revision, state.policy_receipt, args["deadline_ns"] + 1),
                        ):
                            self.assertNotEqual(token, _v2_pending_token(
                                expected, catalog, replacement, cp, policy, deadline, require_terminal=False))
                        legacy = dict(portfolio="portfolio", authority="authority",
                            epoch="epoch", store=store, revision=revision, prior=prior,
                            operation=token, expected="f" * 64)
                        with self.assertRaises(ValueError):
                            _stage_expected(registry, **legacy)
                        with self.assertRaises(ValueError):
                            _StagedCommitFence(registry, **legacy)
                        # The legacy finalizer must not reinterpret typed
                        # PENDING evidence, even without a catalog pin.
                        from alphora._financial_operation_finalization import (
                            _finalize_committed_operation,
                        )
                        final = dict(legacy, request_digest=candidate.request_digest)
                        with self.assertRaisesRegex(
                                ValueError, "FINANCIAL_OPERATION_REGISTRY_UNVERIFIED"):
                            _finalize_committed_operation(
                                registry, expected_catalog=None, **final)
                        # Nor may a V2 catalog be passed to the legacy
                        # finalizer with either a typed or a legacy operation.
                        for operation in (token, candidate.instance):
                            with self.assertRaisesRegex(
                                    ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                                _finalize_committed_operation(
                                    registry, expected_catalog=catalog,
                                    **dict(final, operation=operation))
                        # Check cold persistence immediately after the
                        # refused finalization, not just after a fresh prearm.
                        with closing(sqlite3.connect(registry)) as cold:
                            self.assertEqual(cold.execute(
                                "SELECT * FROM veto_registry_v3").fetchone(), pending)
                            self.assertEqual(cold.execute(
                                "PRAGMA integrity_check").fetchall(), [("ok",)])
                        with closing(sqlite3.connect(store)) as cold:
                            self.assertEqual(tuple(cold.iterdump()), before_dump)
                            self.assertEqual(cold.execute(
                                "PRAGMA integrity_check").fetchall(), [("ok",)])
                    else:
                        with self.assertRaises(ValueError):
                            _prearm_pinned_v2_observation(registry, **args)
                    # Neither failure nor success clears pending or mutates the store.
                    with self.assertRaises(ValueError):
                        _prearm_pinned_v2_observation(registry, **args)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                            expected if scenario in ("wrong-scope", "expired", "authority-loss") else pending)
                    with closing(sqlite3.connect(store)) as db:
                        self.assertEqual(tuple(db.iterdump()), before_dump)
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])


    def test_typed_finalizer_requires_consumed_exact_committed_successor(self):
        self._check_typed_finalizer()

    def test_loss_process_killed_before_independent_latch(self):
        self._check_typed_finalizer(("fenced-terminal-loss-kill-before-latch",))

    def test_loss_process_killed_after_registry_publication(self):
        self._check_typed_finalizer(("fenced-terminal-loss-kill-after-registry",))

    def test_loss_authority_write_failure_quarantines_fresh_intents(self):
        self._check_typed_finalizer(("fenced-terminal-loss-authority-fault",))

    def _check_typed_finalizer(self, scenarios=None):
        from time import monotonic_ns
        from alphora._financial_operation_registry import (
            _OPERATION_DDL, _TERMINAL_DDL, _prearm_pinned_v2_observation,
            _v2_pending_token, _commit_fresh_pinned_v2_observation, _transition,
            _publish_pinned_loss,
        )
        from alphora._independent_veto_prepare import _REGISTERED_DDL
        from alphora._financial_operation_finalization import (
            _finalize_committed_v2_observation, _confirm_v2_terminal_observation,
            _record_terminal,
        )

        session = "2026-12-16"
        for journal in ("DELETE", "WAL"):
            for scenario in (scenarios if scenarios is not None else (
                             "success", "unconsumed", "predecessor", "authority-loss",
                             "fenced-success", "fenced-consumed-fault",
                             "fenced-financial-ack-fault", "fenced-finalizer-ack-fault",
                             "fenced-loss-after-commit", "fenced-terminal-success",
                             "fenced-terminal-ack-fault", "fenced-terminal-insert-fault",
                             "fenced-terminal-later", "fenced-terminal-genesis-downgrade",
                             "fenced-terminal-stage-downgrade",
                             "fenced-terminal-consumed-downgrade",
                             "fenced-terminal-old-pending", "fenced-terminal-old-consumed",
                             "fenced-terminal-old-terminal",
                             "fenced-terminal-observed-loss",
                             "fenced-terminal-loss-registry-fault",
                             "fenced-terminal-unverified-loss",
                             "fenced-terminal-loss-mode-downgrade")):
                with (self.subTest(journal=journal, scenario=scenario),
                      tempfile.TemporaryDirectory() as tmp):
                    root = Path(tmp).resolve()
                    registry, authority, store = (root / n for n in
                        ("registry.db", "authority.db", "financial.db"))
                    _create_financial_store(
                        store, session_id=session,
                        venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                        checkpoint_opening_receipt="a" * 64)
                    with closing(sqlite3.connect(store, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute("PRAGMA foreign_keys=ON")
                        db.execute("PRAGMA recursive_triggers=ON")
                        db.execute("PRAGMA synchronous=FULL")
                        db.execute(_RECEIPT_V2_DDL)
                        db.execute("BEGIN IMMEDIATE")
                        catalog = _catalog(db)
                        checkpoint = SessionEquityCheckpoint(db)
                        state = checkpoint._snapshot_in_transaction()
                        prior = _financial_state_commitment_locked(db, catalog)
                        content, economics = _v2_content_and_economics_locked(db, catalog)
                        checkpoint._observe_in_transaction(
                            session_id=session, equity=D("99999"), receipt="b" * 64,
                            expected_revision=0, reconciled=True, marks_verified=True)
                        after, economic_after = _v2_content_and_economics_locked(db, catalog)
                        row = _ReceiptV2(("portfolio", "authority", "epoch", session),
                            0, 0, 1, "observe-mark", "mark-1", "0" * 64,
                            content, after, economics, economic_after)
                        row = replace(row, request_digest=_request_digest_v2(row))
                        _append_v2_observation_locked(
                            db, catalog, candidate=row, pinned_history=(),
                            pinned_content=content, pinned_economics=economics)
                        expected = _financial_state_commitment_locked(db, catalog)
                        db.rollback()
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    info = store.stat()
                    original = (1, "portfolio", "authority", str(authority), "epoch",
                                None, str(store), info.st_dev, info.st_ino, 0,
                                prior, None, None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   original)
                        if scenario.startswith("fenced-terminal-"):
                            db.execute(_TERMINAL_DDL)
                        db.commit()
                    deadline = monotonic_ns() + 30_000_000_000
                    terminal_mode = scenario.startswith("fenced-terminal-")
                    token = _v2_pending_token(
                        original, catalog, row, 0, state.policy_receipt, deadline,
                        require_terminal=terminal_mode)
                    self.assertNotEqual(token, _v2_pending_token(
                        original, catalog, row, 0, state.policy_receipt, deadline,
                        require_terminal=not terminal_mode))
                    def lose_commit_ack(path, action):
                        # Run the actual SQLite COMMIT before losing its acknowledgement.
                        # Restrict the injected connection to the exact enrolled file;
                        # authority and unrelated registry/financial reads remain real.
                        real_connect = sqlite3.connect
                        commits = []
                        class LostAck(sqlite3.Connection):
                            def commit(self):
                                super().commit()
                                commits.append(self.in_transaction)
                                raise RuntimeError("lost durable commit acknowledgement")

                        def connect(database, *a, **kw):
                            if database == path.as_uri() + "?mode=rw":
                                kw["factory"] = LostAck
                            return real_connect(database, *a, **kw)

                        with patch("sqlite3.connect", side_effect=connect):
                            with self.assertRaisesRegex(RuntimeError, "lost durable commit"):
                                action()
                        self.assertEqual(commits, [False])

                    if scenario.startswith("fenced-"):
                        consumed = 1
                        args = dict(original_row=original, expected_catalog=catalog,
                                    candidate=row, expected=expected,
                                    expected_checkpoint_revision=0,
                                    expected_policy_receipt=state.policy_receipt,
                                    deadline_ns=deadline, equity=D("99999"),
                                    mark_receipt="b" * 64, reconciled=True,
                                    marks_verified=True, require_terminal=terminal_mode)
                        def commit():
                            return _commit_fresh_pinned_v2_observation(registry, **args)
                        # Reproduce the pre-mode-binding token encoding.
                        import hashlib
                        import json
                        from alphora._receipt_persistence_v2 import _values
                        legacy_payload = ("alphora-v2-observation-pending-v1",
                                          original, catalog, _values(row), 0,
                                          state.policy_receipt, deadline)
                        legacy_token = "v2-observation-" + hashlib.sha256(json.dumps(
                            legacy_payload, ensure_ascii=True, separators=(",", ":"),
                            allow_nan=False).encode("ascii")).hexdigest()
                        self.assertNotEqual(legacy_token, token)
                        if scenario in ("fenced-terminal-observed-loss",
                                        "fenced-terminal-loss-registry-fault",
                                        "fenced-terminal-unverified-loss",
                                        "fenced-terminal-loss-mode-downgrade",
                                        "fenced-terminal-loss-kill-before-latch",
                                        "fenced-terminal-loss-kill-after-registry",
                                        "fenced-terminal-loss-authority-fault"):
                            args["equity"] = D("98000")
                            invalid = scenario.endswith("unverified-loss")
                            interrupted = scenario.endswith("registry-fault")
                            downgraded = scenario.endswith("mode-downgrade")
                            killed_before = scenario.endswith("kill-before-latch")
                            killed_after = scenario.endswith("kill-after-registry")
                            authority_fault = scenario.endswith("authority-fault")
                            if invalid:
                                args["marks_verified"] = False
                            loss_payload = ("alphora-v2-observed-loss-v1", token,
                                            args["mark_receipt"], str(args["equity"]))
                            loss_token = "v2-loss-" + hashlib.sha256(json.dumps(
                                loss_payload, ensure_ascii=True, separators=(",", ":"),
                                allow_nan=False).encode("ascii")).hexdigest()
                            calls = []
                            def fail_registry_publication(*a, **kw):
                                calls.append(True)
                                if len(calls) == 2:
                                    if interrupted:
                                        raise OSError("interrupted LOSS registry publication")
                                    # At this cut the financial rollback and independent
                                    # latch are complete, but registry publication has
                                    # not begun. Do not certify a legacy-mode registry.
                                    with closing(sqlite3.connect(registry)) as db:
                                        db.execute("DROP TABLE veto_registry_v3_terminal")
                                        db.commit()
                                return _transition(*a, **kw)
                            if killed_before or killed_after:
                                # Child opens its own SQLite connections; no cleanup on SIGKILL.
                                import multiprocessing
                                import os
                                import signal
                                if "fork" not in multiprocessing.get_all_start_methods():
                                    self.skipTest("requires POSIX fork and SIGKILL")

                                def terminate_here(*a, **kw):
                                    os.kill(os.getpid(), signal.SIGKILL)

                                def transition_then_kill(*a, **kw):
                                    result = _transition(*a, **kw)
                                    if result[5] == loss_token:
                                        terminate_here()
                                    return result

                                def child():
                                    if killed_before:
                                        target = "_prepare_registered_veto"
                                        replacement = terminate_here
                                    else:
                                        target = "_transition"
                                        replacement = transition_then_kill
                                    with patch("alphora._financial_operation_registry." + target,
                                               side_effect=replacement):
                                        commit()

                                proc = multiprocessing.get_context("fork").Process(target=child)
                                proc.start()
                                try:
                                    proc.join(10)
                                    self.assertFalse(proc.is_alive(), "publication cut not reached")
                                    self.assertEqual(proc.exitcode, -signal.SIGKILL)
                                finally:
                                    if proc.is_alive():
                                        proc.kill()
                                        proc.join()
                                    proc.close()
                                # Expiration must not explain the retry refusal.
                                self.assertLess(monotonic_ns(), deadline)
                            elif authority_fault:
                                with patch("alphora._financial_operation_registry._prepare_registered_veto",
                                           side_effect=sqlite3.OperationalError("authority storage full")):
                                    with self.assertRaisesRegex(sqlite3.OperationalError, "storage full"):
                                        commit()
                            elif interrupted:
                                with patch("alphora._financial_operation_registry._transition",
                                           side_effect=fail_registry_publication):
                                    with self.assertRaisesRegex(OSError, "interrupted LOSS"):
                                        commit()
                                self.assertEqual(len(calls), 2)
                            elif downgraded:
                                with patch("alphora._financial_operation_registry._transition",
                                           side_effect=fail_registry_publication):
                                    with self.assertRaises(ValueError):
                                        commit()
                                self.assertEqual(len(calls), 2)
                            else:
                                with self.assertRaises(ValueError):
                                    commit()
                            wanted = original[:11] + (token, None, 0)
                            if not (invalid or interrupted or downgraded or killed_before or authority_fault):
                                wanted = wanted[:5] + (loss_token,) + wanted[6:]
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3")
                                                 .fetchone(), wanted)
                                if downgraded:
                                    self.assertIsNone(cold.execute(
                                        "SELECT name FROM sqlite_master WHERE name=?",
                                        ("veto_registry_v3_terminal",)).fetchone())
                                else:
                                    self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3_terminal")
                                                     .fetchall(), [])
                            with closing(sqlite3.connect(authority)) as cold:
                                self.assertEqual(cold.execute(
                                    "SELECT generation,state,token FROM veto_prepare_v2"
                                ).fetchone(), (0, "CLEAR", None) if (invalid or killed_before or authority_fault) else
                                                 (1, "PENDING", loss_token))
                            with closing(sqlite3.connect(store)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog), prior)
                                self.assertEqual(_v2_history_locked(cold, catalog), ())
                                self.assertEqual(SessionEquityCheckpoint(cold)._snapshot_in_transaction(), state)
                                cold.rollback()
                                self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                            args["equity"] = D("99999")
                            args["marks_verified"] = True
                            if killed_before or killed_after:
                                self.assertLess(monotonic_ns(), deadline)
                            with self.assertRaises(ValueError):
                                commit()
                            if killed_before or killed_after or authority_fault:
                                # Model a distinct valid positive request and exact
                                # successor in a rolled-back fixture transaction.
                                alternate = replace(row, instance="mark-2", request_digest="0" * 64)
                                alternate = replace(alternate, request_digest=_request_digest_v2(alternate))
                                with closing(sqlite3.connect(store, isolation_level=None)) as db:
                                    db.execute("PRAGMA foreign_keys=ON")
                                    db.execute("PRAGMA recursive_triggers=ON")
                                    db.execute("BEGIN IMMEDIATE")
                                    SessionEquityCheckpoint(db)._observe_in_transaction(
                                        session_id=session, equity=D("99999"), receipt="b" * 64,
                                        expected_revision=0, reconciled=True, marks_verified=True)
                                    _append_v2_observation_locked(
                                        db, catalog, candidate=alternate, pinned_history=(),
                                        pinned_content=content, pinned_economics=economics)
                                    alternate_expected = _financial_state_commitment_locked(db, catalog)
                                    db.rollback()
                                self.assertNotEqual(alternate_expected, expected)
                                import multiprocessing
                                fresh_args = dict(args, candidate=alternate,
                                                  expected=alternate_expected,
                                                  deadline_ns=monotonic_ns() + 30_000_000_000)
                                self.assertNotEqual(token, _v2_pending_token(
                                    original, catalog, alternate, 0, state.policy_receipt,
                                    fresh_args["deadline_ns"], require_terminal=True))
                                if "fork" not in multiprocessing.get_all_start_methods():
                                    with self.assertRaises(ValueError):
                                        _commit_fresh_pinned_v2_observation(registry, **fresh_args)
                                else:
                                    ctx = multiprocessing.get_context("fork")
                                    start = ctx.Event()

                                    def compete():
                                        if not start.wait(5):
                                            raise RuntimeError("competitor start timeout")
                                        try:
                                            _commit_fresh_pinned_v2_observation(registry, **fresh_args)
                                        except ValueError:
                                            return
                                        raise AssertionError("quarantine admitted fresh observation")

                                    children = [ctx.Process(target=compete) for _ in range(2)]
                                    try:
                                        for child in children:
                                            child.start()
                                        start.set()
                                        for child in children:
                                            child.join(10)
                                            self.assertFalse(child.is_alive(), "competitor timeout")
                                            self.assertEqual(child.exitcode, 0)
                                    finally:
                                        for child in children:
                                            if child.pid is not None:
                                                if child.is_alive():
                                                    child.kill()
                                                    child.join()
                                                child.close()
                                self.assertLess(monotonic_ns(), fresh_args["deadline_ns"])
                                with closing(sqlite3.connect(registry)) as cold:
                                    self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3")
                                                     .fetchone(), wanted)
                                with closing(sqlite3.connect(authority)) as cold:
                                    self.assertEqual(cold.execute(
                                        "SELECT generation,state,token FROM veto_prepare_v2"
                                    ).fetchone(), (0, "CLEAR", None) if
                                        (killed_before or authority_fault) else (1, "PENDING", loss_token))
                                with closing(sqlite3.connect(store)) as cold:
                                    cold.execute("BEGIN IMMEDIATE")
                                    self.assertEqual(_financial_state_commitment_locked(cold, catalog), prior)
                                    self.assertEqual(_v2_history_locked(cold, catalog), ())
                                    self.assertEqual(SessionEquityCheckpoint(cold)._snapshot_in_transaction(), state)
                                    cold.rollback()
                            continue
                        if scenario in ("fenced-terminal-old-pending",
                                        "fenced-terminal-old-consumed"):
                            started = int(scenario.endswith("-consumed"))
                            wanted = original[:11] + (legacy_token,
                                                      expected if started else None, started)
                            with closing(sqlite3.connect(registry)) as db:
                                db.execute("UPDATE veto_registry_v3 SET operation=?, "
                                           "expected=?, commit_started=?", wanted[11:])
                                db.commit()
                                reg_before = tuple(db.iterdump())
                            with closing(sqlite3.connect(store)) as db:
                                fin_before = tuple(db.iterdump())
                            with self.assertRaises(ValueError):
                                commit()
                            finalize_args = {k: v for k, v in args.items() if k not in
                                             ("equity", "mark_receipt", "reconciled", "marks_verified")}
                            with self.assertRaises(ValueError):
                                _finalize_committed_v2_observation(registry, **finalize_args)
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(tuple(cold.iterdump()), reg_before)
                                self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3")
                                                 .fetchone(), wanted)
                            with closing(sqlite3.connect(store)) as cold:
                                self.assertEqual(tuple(cold.iterdump()), fin_before)
                            continue
                        if scenario in ("fenced-terminal-genesis-downgrade",
                                        "fenced-terminal-stage-downgrade",
                                        "fenced-terminal-consumed-downgrade"):
                            def drop_terminal():
                                with closing(sqlite3.connect(registry)) as db:
                                    db.execute("DROP TABLE veto_registry_v3_terminal")
                                    db.commit()
                            if scenario == "fenced-terminal-genesis-downgrade":
                                drop_terminal()
                                with self.assertRaises(ValueError):
                                    commit()
                                wanted = original
                            else:
                                def downgrade_after_prearm(*a, **kw):
                                    result = _transition(*a, **kw)
                                    after_consumption = scenario.endswith("-consumed-downgrade")
                                    if result[13] == int(after_consumption):
                                        drop_terminal()
                                    return result
                                with patch("alphora._financial_operation_registry._transition",
                                           side_effect=downgrade_after_prearm):
                                    with self.assertRaises(ValueError):
                                        commit()
                                wanted = (original[:11] + (token, expected, 1)
                                          if scenario.endswith("-consumed-downgrade") else
                                          original[:11] + (token, None, 0))
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3").fetchone(), wanted)
                            with closing(sqlite3.connect(store)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog), prior)
                                self.assertEqual(_v2_history_locked(cold, catalog), ())
                                cold.rollback()
                            continue
                        if scenario == "fenced-consumed-fault":
                            def lose_ack(*a, **kw):
                                result = _transition(*a, **kw)
                                if result[13] == 1:
                                    raise RuntimeError("lost consumption acknowledgement")
                                return result
                            with patch("alphora._financial_operation_registry._transition",
                                       side_effect=lose_ack):
                                with self.assertRaisesRegex(RuntimeError, "lost consumption"):
                                    commit()
                            with closing(sqlite3.connect(store)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog),
                                                 prior)
                                self.assertEqual(_v2_history_locked(cold, catalog), ())
                                cold.rollback()
                        elif scenario == "fenced-financial-ack-fault":
                            lose_commit_ack(store, commit)
                        else:
                            self.assertEqual(commit(), original[:11] + (token, expected, 1))
                        # All actual commits (even an unacknowledged one) must be
                        # visible exactly once from a fresh connection.
                        if scenario != "fenced-consumed-fault":
                            with closing(sqlite3.connect(store)) as cold:
                                cold.execute("BEGIN IMMEDIATE")
                                self.assertEqual(_financial_state_commitment_locked(cold, catalog),
                                                 expected)
                                self.assertEqual(_v2_history_locked(cold, catalog), (row,))
                                self.assertEqual(SessionEquityCheckpoint(cold)
                                                 ._snapshot_in_transaction().revision, 1)
                                cold.rollback()
                        with self.assertRaises(ValueError):
                            commit()
                    else:
                        _prearm_pinned_v2_observation(
                            registry, expected_row=original, expected_catalog=catalog,
                            candidate=row, expected_checkpoint_revision=0,
                            expected_policy_receipt=state.policy_receipt, deadline_ns=deadline,
                            require_terminal=False)
                        # Synthetic consumed-attempt fixture, not an operational
                        # commit fence. Exercise the new finalizer independently.
                        consumed = int(scenario != "unconsumed")
                        with closing(sqlite3.connect(registry)) as db:
                            db.execute("UPDATE veto_registry_v3 SET expected=?,commit_started=?",
                                       (expected, consumed))
                            db.commit()
                        if scenario != "predecessor":
                            with closing(sqlite3.connect(store, isolation_level=None)) as db:
                                db.execute("PRAGMA foreign_keys=ON")
                                db.execute("PRAGMA recursive_triggers=ON")
                                db.execute("PRAGMA synchronous=FULL")
                                db.execute("BEGIN IMMEDIATE")
                                _stage_v2_positive_observation_locked(
                                    db, catalog, candidate=row, pinned_full_prior=prior,
                                    pinned_full_expected=expected, equity=D("99999"),
                                    mark_receipt="b" * 64, expected_checkpoint_revision=0,
                                    reconciled=True, marks_verified=True)
                                db.commit()
                    if scenario in ("authority-loss", "fenced-loss-after-commit"):
                        # Independent veto persisted; registry publication absent.
                        with closing(sqlite3.connect(authority)) as db:
                            db.execute("UPDATE veto_prepare_v2 SET generation=1,state='PENDING',token='loss'")
                            db.commit()
                    with closing(sqlite3.connect(store)) as db:
                        before = tuple(db.iterdump())
                    pending = original[:11] + (token, expected, consumed)
                    args = dict(original_row=original, expected_catalog=catalog,
                                candidate=row, expected=expected,
                                expected_checkpoint_revision=0,
                                expected_policy_receipt=state.policy_receipt, deadline_ns=deadline,
                                require_terminal=scenario.startswith("fenced-terminal-"))
                    if args["require_terminal"]:
                        with self.assertRaises(ValueError):
                            _finalize_committed_v2_observation(
                                registry, **dict(args, require_terminal=False))
                    with self.assertRaises(ValueError):
                        _finalize_committed_v2_observation(
                            registry, **dict(args, deadline_ns=deadline + 1))
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         pending)
                    if scenario in ("success", "fenced-success",
                                    "fenced-financial-ack-fault", "fenced-finalizer-ack-fault",
                                    "fenced-terminal-success", "fenced-terminal-ack-fault",
                                    "fenced-terminal-insert-fault", "fenced-terminal-later",
                                    "fenced-terminal-old-terminal"):
                        finalized = original[:9] + (1, expected, None, None, 0)
                        if scenario == "fenced-terminal-insert-fault":
                            def fail_insert(db, terminal):
                                _record_terminal(db, terminal)
                                raise sqlite3.OperationalError("terminal storage fault")
                            with patch("alphora._financial_operation_finalization._record_terminal",
                                       side_effect=fail_insert):
                                with self.assertRaisesRegex(sqlite3.OperationalError,
                                                            "terminal storage fault"):
                                    _finalize_committed_v2_observation(registry, **args)
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3")
                                                 .fetchone(), pending)
                                self.assertEqual(cold.execute(
                                    "SELECT * FROM veto_registry_v3_terminal").fetchall(), [])
                            self.assertEqual(_finalize_committed_v2_observation(registry, **args),
                                             finalized)
                        elif scenario in ("fenced-finalizer-ack-fault", "fenced-terminal-ack-fault"):
                            lose_commit_ack(registry, lambda:
                                _finalize_committed_v2_observation(registry, **args))
                            # The actual finalization survived the exception;
                            # terminal-enabled replay is a distinct read-only path.
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3")
                                                 .fetchone(), finalized)
                        else:
                            self.assertEqual(_finalize_committed_v2_observation(registry, **args),
                                             finalized)
                        # Never repeat finalization; historical confirmation has
                        # its own evidence-only entry point.
                        with self.assertRaises(ValueError):
                            _finalize_committed_v2_observation(registry, **args)
                        if scenario.startswith("fenced-terminal-"):
                            terminal = (1, token, prior, expected)
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(cold.execute(
                                    "SELECT * FROM veto_registry_v3_terminal").fetchall(), [terminal])
                                registry_dump = tuple(cold.iterdump())
                            replay = dict(args, current_row=finalized)
                            del replay["require_terminal"]
                            self.assertEqual(_confirm_v2_terminal_observation(registry, **replay),
                                             terminal)
                            if scenario == "fenced-terminal-old-terminal":
                                # Model a previous-version terminal token with identical
                                # financial evidence. It is not a current-mode receipt.
                                with closing(sqlite3.connect(registry)) as db:
                                    db.execute("UPDATE veto_registry_v3_terminal SET operation=?",
                                               (legacy_token,))
                                    db.commit()
                                    old_dump = tuple(db.iterdump())
                                with self.assertRaises(ValueError):
                                    _confirm_v2_terminal_observation(registry, **replay)
                                with self.assertRaises(ValueError):
                                    _finalize_committed_v2_observation(registry, **args)
                                with self.assertRaises(ValueError):
                                    _commit_fresh_pinned_v2_observation(
                                        registry, **args, equity=D("99999"),
                                        mark_receipt="b" * 64, reconciled=True, marks_verified=True)
                                with closing(sqlite3.connect(registry)) as cold:
                                    self.assertEqual(tuple(cold.iterdump()), old_dump)
                                with closing(sqlite3.connect(store)) as cold:
                                    self.assertEqual(tuple(cold.iterdump()), before)
                                continue
                            for change in (dict(deadline_ns=deadline + 1),
                                           dict(expected="f" * 64),
                                           dict(current_row=original)):
                                with self.assertRaises(ValueError):
                                    _confirm_v2_terminal_observation(registry, **dict(replay, **change))
                            with closing(sqlite3.connect(registry)) as cold:
                                self.assertEqual(tuple(cold.iterdump()), registry_dump)
                    else:
                        finalized = pending
                        with self.assertRaises(ValueError):
                            _finalize_committed_v2_observation(registry, **args)
                    with closing(sqlite3.connect(registry)) as cold:
                        self.assertEqual(cold.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         finalized)
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    with closing(sqlite3.connect(store)) as cold:
                        self.assertEqual(tuple(cold.iterdump()), before)
                        self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    if scenario == "fenced-terminal-later":
                        # Form a second exact observation through the actual
                        # protected owner, not a synthetic registry revision.
                        with closing(sqlite3.connect(store, isolation_level=None)) as db:
                            db.execute("PRAGMA foreign_keys=ON")
                            db.execute("PRAGMA recursive_triggers=ON")
                            db.execute("PRAGMA synchronous=FULL")
                            db.execute("BEGIN IMMEDIATE")
                            cp = SessionEquityCheckpoint(db)
                            cp._observe_in_transaction(
                                session_id=session, equity=D("99998"), receipt="c" * 64,
                                expected_revision=1, reconciled=True, marks_verified=True)
                            after2, economic2 = _v2_content_and_economics_locked(db, catalog)
                            row2 = _ReceiptV2(row.scope, 0, 0, 2, "observe-mark", "mark-2",
                                "0" * 64, row.expected, after2, row.economic_expected, economic2)
                            row2 = replace(row2, request_digest=_request_digest_v2(row2))
                            _append_v2_observation_locked(
                                db, catalog, candidate=row2, pinned_history=(row,),
                                pinned_content=row.expected, pinned_economics=row.economic_expected)
                            expected2 = _financial_state_commitment_locked(db, catalog)
                            db.rollback()
                        args2 = dict(original_row=finalized, expected_catalog=catalog,
                                     candidate=row2, expected=expected2,
                                     expected_checkpoint_revision=1,
                                     expected_policy_receipt=state.policy_receipt,
                                     deadline_ns=monotonic_ns() + 30_000_000_000)
                        _commit_fresh_pinned_v2_observation(
                            registry, **args2, equity=D("99998"), mark_receipt="c" * 64,
                            reconciled=True, marks_verified=True, require_terminal=True)
                        later = _finalize_committed_v2_observation(
                            registry, **args2, require_terminal=True)
                        self.assertEqual(later[9:11], (2, expected2))
                        # Actual independent LOSS publication is sticky; a
                        # historical result is not permission to admit again.
                        halted = _publish_pinned_loss(registry, expected_row=later, token="loss",
                                                      require_terminal=True)
                        with closing(sqlite3.connect(registry)) as db:
                            reg_dump = tuple(db.iterdump())
                        with closing(sqlite3.connect(store)) as db:
                            fin_dump = tuple(db.iterdump())
                        self.assertEqual(_confirm_v2_terminal_observation(
                            registry, **dict(replay, current_row=halted)), terminal)
                        with self.assertRaises(ValueError):
                            _confirm_v2_terminal_observation(registry, **dict(replay, current_row=finalized))
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(tuple(db.iterdump()), reg_dump)
                        with closing(sqlite3.connect(store)) as db:
                            self.assertEqual(tuple(db.iterdump()), fin_dump)
                        with closing(sqlite3.connect(authority)) as db:
                            self.assertEqual(db.execute(
                                "SELECT generation,state,token FROM veto_prepare_v2"
                            ).fetchone(), (1, "PENDING", "loss"))
                    if scenario in ("authority-loss", "fenced-loss-after-commit"):
                        with closing(sqlite3.connect(authority)) as cold:
                            self.assertEqual(cold.execute(
                                "SELECT generation,state,token FROM veto_prepare_v2"
                            ).fetchone(), (1, "PENDING", "loss"))
