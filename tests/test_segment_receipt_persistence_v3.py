"""Fresh-genesis V3 receipt catalog and noncircular commitment domains."""
from contextlib import closing
from dataclasses import astuple, replace
import hashlib
import json
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import (
    _catalog, _financial_state_evidence_locked, _reference_financial_catalog,
)
from alphora._financial_transaction import _reject_unsupported_receipt_store
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora._session_segment_history import _SessionBoundaryV3
from alphora._segment_receipt_persistence_v3 import _segment_history_locked, _encode

SESSION = "2026-12-16"
CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))


def _die_during_terminal(registry, inputs, after_commit):
    """Real child process exit at a terminal commit boundary (no cleanup)."""
    import os
    from unittest.mock import patch
    from alphora import _financial_operation_finalization as finalization
    from alphora import _segment_observation_owner_v3 as owner

    finalize = (owner._finalize_next_pinned_v3_observation
                if "prior_terminals" in inputs else owner._finalize_first_pinned_v3_observation)
    if after_commit:
        real_open = owner._open
        count = 0

        def crash_before_cold_read(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                os._exit(77)
            return real_open(*args, **kwargs)

        with patch.object(owner, "_open", side_effect=crash_before_cold_read):
            finalize(registry, **inputs)
    else:
        real_record = finalization._record_terminal

        def crash_after_record(*args, **kwargs):
            real_record(*args, **kwargs)
            os._exit(77)

        with patch.object(finalization, "_record_terminal", side_effect=crash_after_record):
            finalize(registry, **inputs)
    os._exit(78)  # the intended boundary was not reached


def _die_during_successor_financial(registry, inputs, cut):
    """Terminate a real owner process after consume, financial commit or LOSS."""
    import os
    from contextlib import contextmanager
    from unittest.mock import patch
    from alphora import _segment_observation_owner_v3 as owner

    real_open = owner._open_enrolled_financial_connection
    real_commitment = owner._financial_state_commitment_locked
    real_read = owner._read
    real_loss = owner._publish_pinned_loss
    financial = None
    fenced = False

    @contextmanager
    def capture(*args, **kwargs):
        nonlocal financial
        with real_open(*args, **kwargs) as db:
            financial = db
            yield db

    def cut_at_fence(db, *args, **kwargs):
        nonlocal fenced
        result = real_commitment(db, *args, **kwargs)
        # In this owner the full commitment is checked after durable consume,
        # under the registry lock, immediately before the financial COMMIT.
        if db is financial and db.in_transaction:
            fenced = True
            if cut == "before-financial":
                os._exit(77)
        return result

    def cut_after_commit(*args, **kwargs):
        if cut == "after-financial" and fenced and not financial.in_transaction:
            os._exit(77)
        return real_read(*args, **kwargs)

    def cut_at_loss(*args, **kwargs):
        if cut == "before-loss":
            os._exit(77)
        result = real_loss(*args, **kwargs)
        if cut == "after-loss":
            os._exit(77)
        return result

    with patch.object(owner, "_open_enrolled_financial_connection", capture), \
            patch.object(owner, "_financial_state_commitment_locked", cut_at_fence), \
            patch.object(owner, "_read", cut_after_commit), \
            patch.object(owner, "_publish_pinned_loss", cut_at_loss):
        owner._commit_next_pinned_v3_observation(registry, **inputs)
    os._exit(78)


class SegmentReceiptPersistenceTests(unittest.TestCase):
    def test_fresh_genesis_is_opt_in_and_legacy_owner_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new.db"
            args = dict(session_id=SESSION, venue_config=CONFIG,
                        checkpoint_opening_receipt="a" * 64)
            _create_financial_store(path, **args, segment_bearing=True)
            catalog = _reference_financial_catalog(**args, segment_bearing=True)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_catalog(db), catalog)
                with self.assertRaisesRegex(ValueError, "FINANCIAL_RECEIPT_VERSION_UNSUPPORTED"):
                    _reject_unsupported_receipt_store(db)
                before = tuple(_financial_state_evidence_locked(db, catalog, domain=d)[0]
                               for d in ("full", "receipt-content-v3", "receipt-economics-v3"))
                self.assertEqual(len(set(before)), 3)
                # Deliberately malformed fixture row, never admitted as a receipt:
                # every row must affect full-state commitment, even malformed.
                db.execute("INSERT INTO main.financial_operation_receipts_v3 VALUES (1,'x','bad')")
                after = tuple(_financial_state_evidence_locked(db, catalog, domain=d)[0]
                              for d in ("full", "receipt-content-v3", "receipt-economics-v3"))
                self.assertNotEqual(before[0], after[0])
                self.assertEqual(before[1:], after[1:])
                with self.assertRaises(ValueError):
                    _financial_state_evidence_locked(db, catalog, domain="receipt-content-v2")
                db.execute("ROLLBACK")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM financial_operation_receipts_v3").fetchone(), (0,))
            with self.assertRaises(FileExistsError):
                _create_financial_store(path, **args, segment_bearing=True)
            for changes in (dict(receipt_bearing=True), dict(capacity_bearing=True),
                            dict(checkpoint_opening_receipt=None)):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    _create_financial_store(Path(directory) / "invalid.db",
                                            **(args | changes), segment_bearing=True)
            self.assertFalse((Path(directory) / "invalid.db").exists())


    def _persist_fixture(self, path):
        # Test-only direct writes: structural evidence, not operational authority.
        args = dict(session_id=SESSION, venue_config=CONFIG,
                    checkpoint_opening_receipt="a" * 64, segment_bearing=True)
        _create_financial_store(path, **args)
        catalog = _reference_financial_catalog(**args)
        scope = ("portfolio", "authority", "epoch", SESSION)
        next_scope = (*scope[:3], "2026-12-17")
        def d(n):
            return f"{n:064x}"
        def frame(payload):
            return hashlib.sha256(json.dumps(
                payload, ensure_ascii=True, separators=(",", ":"),
                allow_nan=False).encode("ascii")).hexdigest()
        first = _ReceiptV2(scope, 1, 1, 1, "observe-mark", "m" * 128,
                           d(0), d(1), d(2), d(10), d(10))
        first = replace(first, request_digest=_request_digest_v2(first))
        boundary = _SessionBoundaryV3(2, "roll", SESSION, next_scope[3], 1, 2, 1,
                                      d(2), d(3), d(10), d(11), d(80), d(81), d(90))
        rows = (first, boundary)
        chain = frame(("alphora-segment-genesis-v3", scope, 1, 1, d(1), d(10), d(90)))
        for tag, row in zip(("observation-or-order-v2", "boundary-v3"), rows):
            chain = frame(("alphora-segment-chain-v3", chain, tag, astuple(row)))
        pins = dict(genesis_scope=scope, genesis_session_revision=1, policy_revision=1,
                    genesis=d(1), economic_genesis=d(10), origin_history_receipt=d(90),
                    pinned_revision=2, pinned_scope=next_scope, pinned_session_revision=2,
                    pinned_head=d(3), pinned_economic_head=d(11), pinned_chain=chain)
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                           [(row.successor, row.instance, _encode(row)) for row in rows])
        return catalog, rows, pins

    def test_reader_reopens_mixed_history_and_rejects_pin_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            catalog, rows, pins = self._persist_fixture(path)
            for _ in range(2):
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("BEGIN")
                    self.assertEqual(_segment_history_locked(db, catalog, pins=pins), rows)
                    for key, value in (("pinned_chain", "0" * 64),
                                       ("pinned_revision", 1),
                                       ("pinned_session_revision", 1)):
                        with self.subTest(key=key), self.assertRaises(ValueError):
                            _segment_history_locked(db, catalog, pins=pins | {key: value})
                    db.execute("ROLLBACK")
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for sql in (
                    "DELETE FROM main.financial_operation_receipts_v3 WHERE successor=2",
                    "UPDATE main.financial_operation_receipts_v3 SET successor=3 WHERE successor=1",
                    "UPDATE main.financial_operation_receipts_v3 SET instance='wrong' WHERE successor=1",
                ):
                    with self.subTest(sql=sql):
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(sql)
                        with self.assertRaises(ValueError):
                            _segment_history_locked(db, catalog, pins=pins)
                        db.execute("ROLLBACK")

    def test_reader_bounds_both_fields_before_materialization(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            catalog, _, pins = self._persist_fixture(path)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for column, value in (
                    ("instance", "x\0" + "z" * 1000000),
                    ("evidence", "x\0" + "z" * 1000000),
                    ("instance", "x" * 129),
                    ("evidence", "x" * 4097),
                    ("instance", "é" * 65),
                    ("evidence", "é" * 2049),
                    ("instance", b"x"), ("evidence", b"x"),
                    ("instance", ""), ("evidence", ""),
                ):
                    with self.subTest(column=column, size=len(value)):
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(f"UPDATE main.financial_operation_receipts_v3 SET {column}=? "
                                   "WHERE successor=1", (value,))
                        statements = []
                        db.set_trace_callback(statements.append)
                        try:
                            with self.assertRaisesRegex(ValueError, "V3_SEGMENT_RECEIPT_PERSISTENCE_UNVERIFIED"):
                                _segment_history_locked(db, catalog, pins=pins)
                        finally:
                            db.set_trace_callback(None)
                            db.execute("ROLLBACK")
                        self.assertFalse(any("SELECT instance,evidence FROM" in sql
                                             for sql in statements), statements)


    def test_observation_stage_real_checkpoint_receipt_and_rollback(self):
        from alphora._segment_receipt_persistence_v3 import (
            _stage_v3_positive_observation_locked, _V3ObservedLoss,
        )
        from alphora.session_equity import SessionEquityCheckpoint

        for journal, mode in ((j, m) for j in ("DELETE", "WAL")
                              for m in ("stage", "owner-positive", "owner-loss",
                                        "owner-invalid", "owner-mutated", "owner-interrupted",
                                        "owner-crash-before", "owner-crash-after",
                                        "owner-successive", "owner-successive-loss",
                                        "owner-successive-competing",
                                        "owner-successive-crash-before",
                                        "owner-successive-crash-after",
                                        "owner-successive-financial-before",
                                        "owner-successive-financial-after",
                                        "owner-successive-loss-before",
                                        "owner-successive-loss-after")):
            with self.subTest(journal=journal, mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "stage.db"
                args = dict(session_id=SESSION, venue_config=CONFIG,
                            checkpoint_opening_receipt="a" * 64, segment_bearing=True)
                _create_financial_store(path, **args)
                catalog = _reference_financial_catalog(**args)
                scope = ("portfolio", "authority", "epoch", SESSION)
                def frame(payload):
                    return hashlib.sha256(json.dumps(
                        payload, ensure_ascii=True, separators=(",", ":"),
                        allow_nan=False).encode("ascii")).hexdigest()

                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    def digest(domain="full"):
                        return _financial_state_evidence_locked(db, catalog, domain=domain)[0]
                    db.execute("BEGIN IMMEDIATE")
                    checkpoint = SessionEquityCheckpoint(db)
                    initial = checkpoint._snapshot_in_transaction()
                    full = digest()
                    prior = digest("receipt-content-v3")
                    economics = digest("receipt-economics-v3")
                    origin = "d" * 64
                    chain = frame(("alphora-segment-genesis-v3", scope, 0, 0,
                                   prior, economics, origin))
                    pins = dict(genesis_scope=scope, genesis_session_revision=0,
                                policy_revision=0, genesis=prior, economic_genesis=economics,
                                origin_history_receipt=origin, pinned_revision=0,
                                pinned_scope=scope, pinned_session_revision=0,
                                pinned_head=prior, pinned_economic_head=economics,
                                pinned_chain=chain)
                    mark = dict(session_id=SESSION, equity=D("99999.99"),
                                receipt="b" * 64, expected_revision=0,
                                reconciled=True, marks_verified=True)
                    # Independently construct expected state in a rolled-back
                    # fixture transaction, not with the stage being tested.
                    expected_state = checkpoint._observe_in_transaction(**mark)
                    after = digest("receipt-content-v3")
                    self.assertEqual(digest("receipt-economics-v3"), economics)
                    row = _ReceiptV2(scope, 0, 0, 1, "observe-mark", "mark-1",
                                     "0" * 64, prior, after, economics, economics)
                    row = replace(row, request_digest=_request_digest_v2(row))
                    successor = pins | dict(pinned_revision=1, pinned_head=after,
                        pinned_chain=frame(("alphora-segment-chain-v3", chain,
                                            "observation-or-order-v2", astuple(row))))
                    db.execute("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                               (row.successor, row.instance, _encode(row)))
                    expected = digest()
                    db.rollback()

                    def stage(**overrides):
                        inputs = dict(candidate=row, predecessor_pins=pins,
                                      successor_pins=successor, pinned_full_prior=full,
                                      pinned_full_expected=expected, equity=mark["equity"],
                                      mark_receipt=mark["receipt"], expected_checkpoint_revision=0,
                                      expected_policy_receipt=initial.policy_receipt,
                                      reconciled=True, marks_verified=True)
                        return _stage_v3_positive_observation_locked(
                            db, catalog, **(inputs | overrides))

                    if mode != "stage":
                        self._exercise_first_owner(
                            path, catalog, row, pins, successor, full, expected,
                            initial, expected_state, mark, mode, journal)
                        continue

                    for overrides in (
                        dict(pinned_full_prior="f" * 64),
                        dict(pinned_full_expected="f" * 64),  # after receipt INSERT
                        dict(successor_pins=successor | dict(pinned_chain="f" * 64)),
                        dict(expected_checkpoint_revision=1),
                        dict(expected_policy_receipt="f" * 64),
                        dict(marks_verified=False),
                        dict(equity=D("98000.01")),
                    ):
                        with self.subTest(overrides=overrides):
                            db.execute("BEGIN IMMEDIATE")
                            with self.assertRaises(ValueError):
                                stage(**overrides)
                            self.assertFalse(db.in_transaction)
                            db.commit()  # cannot commit a partial stage
                            db.execute("BEGIN IMMEDIATE")
                            self.assertEqual(digest(), full)
                            self.assertEqual(_segment_history_locked(db, catalog, pins=pins), ())
                            self.assertEqual(checkpoint._snapshot_in_transaction(), initial)
                            db.rollback()

                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(_V3ObservedLoss):
                        stage(equity=D("98000"))
                    self.assertFalse(db.in_transaction)
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(digest(), full)
                    self.assertEqual(stage(), expected_state)
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(digest(), expected)
                    db.commit()  # fixture only: no operational registry authority

                    # Replay is not a second fresh mutation.
                    db.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(ValueError):
                        stage()
                    self.assertFalse(db.in_transaction)
                with closing(sqlite3.connect(path, isolation_level=None)) as cold:
                    cold.execute("BEGIN IMMEDIATE")
                    self.assertEqual(_segment_history_locked(cold, catalog, pins=successor), (row,))
                    self.assertEqual(_financial_state_evidence_locked(cold, catalog)[0], expected)
                    self.assertEqual(SessionEquityCheckpoint(cold)._snapshot_in_transaction(),
                                     expected_state)
                    self.assertEqual(cold.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    cold.rollback()


    def _exercise_first_owner(self, path, catalog, row, pins, successor, full,
                              expected, initial, expected_state, mark, mode, journal):
        from time import monotonic_ns
        from unittest.mock import patch
        from alphora._independent_veto_prepare import _REGISTERED_DDL
        from alphora._financial_operation_registry import (
            _OPERATION_DDL, _TERMINAL_DDL, _legacy_operation,
        )
        from alphora._segment_observation_owner_v3 import (
            _commit_first_pinned_v3_observation, _finalize_first_pinned_v3_observation,
            _confirm_first_pinned_v3_observation,
        )
        from alphora import _segment_receipt_persistence_v3 as stage_module
        from alphora.session_equity import SessionEquityCheckpoint

        registry, authority = (path.with_name(name) for name in
                               ("registry.db", "authority.db"))
        with closing(sqlite3.connect(authority)) as db:
            db.execute(_REGISTERED_DDL)
            db.execute("INSERT INTO veto_prepare_v2 VALUES "
                       "(1,'portfolio','authority',0,'CLEAR',NULL)")
            db.commit()
        stat = path.stat()
        original = (1, "portfolio", "authority", str(authority), "epoch", None,
                    str(path), stat.st_dev, stat.st_ino, 0, full, None, None, 0)
        with closing(sqlite3.connect(registry)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_OPERATION_DDL)
            db.execute(_TERMINAL_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       original)
            db.commit()

        inputs = dict(original_row=original, expected_catalog=catalog,
                      candidate=row, predecessor_pins=pins, successor_pins=successor,
                      expected=expected, equity=(D("98000") if mode in
                          ("owner-loss", "owner-interrupted") else mark["equity"]),
                      mark_receipt=mark["receipt"], expected_checkpoint_revision=0,
                      expected_policy_receipt=initial.policy_receipt,
                      deadline_ns=monotonic_ns() + 60_000_000_000,
                      reconciled=True, marks_verified=(mode != "owner-invalid"))
        def invoke():
            return _commit_first_pinned_v3_observation(registry, **inputs)

        positive = mode in ("owner-positive", "owner-crash-before", "owner-crash-after",
                            "owner-successive", "owner-successive-loss",
                            "owner-successive-competing",
                            "owner-successive-crash-before", "owner-successive-crash-after",
                            "owner-successive-financial-before", "owner-successive-financial-after",
                            "owner-successive-loss-before", "owner-successive-loss-after")
        if positive:
            result = invoke()
            self.assertEqual(result[12:], (expected, 1))
        elif mode == "owner-mutated":
            real_stage = stage_module._stage_v3_positive_observation_locked
            def adjacent_mutation(db, *args, **kwargs):
                result = real_stage(db, *args, **kwargs)
                db.execute("DELETE FROM main.financial_operation_receipts_v3")
                return result
            with patch.object(stage_module, "_stage_v3_positive_observation_locked",
                              side_effect=adjacent_mutation):
                with self.assertRaises(ValueError):
                    invoke()
        elif mode == "owner-interrupted":
            with patch("alphora._segment_observation_owner_v3._publish_pinned_loss",
                       side_effect=RuntimeError("interrupted publication")):
                with self.assertRaisesRegex(RuntimeError, "interrupted publication"):
                    invoke()
        else:
            with self.assertRaises(ValueError):
                invoke()

        # A cold read must see the exact durable quarantine even when
        # financial DML or LOSS publication failed. No fresh retry.
        with closing(sqlite3.connect(registry)) as db:
            pending = db.execute("SELECT * FROM veto_registry_v3").fetchone()
            self.assertEqual(pending[9:11], (0, full))
            self.assertTrue(pending[11].startswith("v3-observation-"))
            self.assertEqual(pending[12:], (expected, 1) if positive or mode == "owner-mutated" else (None, 0))
            self.assertEqual(db.execute("SELECT count(*) FROM veto_registry_v3_terminal").fetchone(), (0,))
        with self.assertRaises(ValueError):
            _legacy_operation(pending[11])
        with closing(sqlite3.connect(authority)) as db:
            veto = db.execute("SELECT state,token FROM veto_prepare_v2").fetchone()
            if mode == "owner-loss":
                self.assertEqual(veto, ("PENDING", pending[5]))
                self.assertTrue(pending[5].startswith("v3-loss-"))
            else:
                self.assertEqual(veto, ("CLEAR", None))
                self.assertIsNone(pending[5])
        with self.assertRaises(ValueError):
            invoke()
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(_financial_state_evidence_locked(db, catalog)[0],
                             expected if positive else full)
            self.assertEqual(_segment_history_locked(db, catalog, pins=successor if positive else pins),
                             (row,) if positive else ())
            self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction(),
                             expected_state if positive else initial)
            db.rollback()

        # Recovery may finalize only the exact already committed successor.
        # All rejected attempts leave the original registry and financial
        # state unchanged, including an observed or interrupted LOSS.
        def finalize(**overrides):
            return _finalize_first_pinned_v3_observation(registry, **(inputs | overrides))
        def confirm(**overrides):
            return _confirm_first_pinned_v3_observation(registry, **(inputs | overrides))

        with self.assertRaises(ValueError):
            confirm()  # read-only recovery cannot finish a consumed PENDING
        if positive:
            for overrides in (dict(mark_receipt="c" * 64),
                              dict(deadline_ns=inputs["deadline_ns"] + 1),
                              dict(successor_pins=successor | dict(pinned_chain="f" * 64))):
                with self.assertRaises(ValueError):
                    finalize(**overrides)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), pending)
            if mode in ("owner-crash-before", "owner-crash-after"):
                from multiprocessing import get_context
                child = get_context("spawn").Process(
                    target=_die_during_terminal,
                    args=(registry, inputs, mode == "owner-crash-after"))
                child.start()
                try:
                    child.join(30)
                    self.assertEqual(child.exitcode, 77)
                finally:
                    if child.is_alive():
                        child.kill()
                        child.join(10)
                    child.close()
                if mode == "owner-crash-before":
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), pending)
                        self.assertEqual(db.execute("SELECT count(*) FROM veto_registry_v3_terminal").fetchone(), (0,))
                    with self.assertRaises(ValueError):
                        confirm()
                    result = finalize()
                else:
                    with self.assertRaises(ValueError):
                        finalize()  # no replay after durable terminal commit
                    result = confirm()
            else:
                result = finalize()
            self.assertEqual(result[9:], (1, expected, None, None, 0))
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), result)
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal").fetchall(),
                                 [(1, pending[11], full, expected)])
            with self.assertRaises(ValueError):
                finalize()
            with self.assertRaises(ValueError):
                invoke()
            self.assertEqual(confirm(), result)
            for overrides in (dict(deadline_ns=inputs["deadline_ns"] + 1),
                              dict(mark_receipt="c" * 64),
                              dict(successor_pins=successor | dict(pinned_chain="f" * 64))):
                with self.assertRaises(ValueError):
                    confirm(**overrides)
            # The cold ledger remains byte-for-byte equivalent by full commitment.
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_financial_state_evidence_locked(db, catalog)[0], expected)
                self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction(), expected_state)
                db.rollback()
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), result)
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal").fetchall(),
                                 [(1, pending[11], full, expected)])
            if mode.startswith("owner-successive"):
                self._exercise_next_owner(path, registry, authority, catalog, row,
                                          successor, result, (1, pending[11], full, expected),
                                          mode)
        else:
            with self.assertRaises(ValueError):
                finalize()
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), pending)
                self.assertEqual(db.execute("SELECT count(*) FROM veto_registry_v3_terminal").fetchone(), (0,))

    def _exercise_next_owner(self, path, registry, authority, catalog, first,
                             pins, original, terminal, mode):
        from time import monotonic_ns
        from alphora._segment_observation_owner_v3 import (
            _commit_next_pinned_v3_observation, _finalize_next_pinned_v3_observation,
            _confirm_next_pinned_v3_observation,
        )
        from alphora._segment_receipt_persistence_v3 import _V3ObservedLoss
        from alphora._session_segment_history import _frame
        from alphora.session_equity import SessionEquityCheckpoint

        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("BEGIN IMMEDIATE")
            checkpoint = SessionEquityCheckpoint(db)
            before = checkpoint._snapshot_in_transaction()
            mark = dict(session_id=SESSION, equity=D("98000.01"),
                        receipt="c" * 64, expected_revision=before.revision,
                        reconciled=True, marks_verified=True)
            after = checkpoint._observe_in_transaction(**mark)
            content = _financial_state_evidence_locked(db, catalog, domain="receipt-content-v3")[0]
            economics = _financial_state_evidence_locked(db, catalog, domain="receipt-economics-v3")[0]
            second = replace(first, successor=2, instance="mark-2",
                             prior=first.expected, expected=content,
                             economic_prior=first.economic_expected,
                             economic_expected=economics, request_digest="0" * 64)
            second = replace(second, request_digest=_request_digest_v2(second))
            successor = pins | dict(pinned_revision=2, pinned_head=content,
                pinned_economic_head=economics,
                pinned_chain=_frame(("alphora-segment-chain-v3", pins["pinned_chain"],
                                     "observation-or-order-v2", astuple(second))))
            db.execute("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                       (2, second.instance, _encode(second)))
            expected = _financial_state_evidence_locked(db, catalog)[0]
            db.rollback()

        inputs = dict(original_row=original, expected_catalog=catalog,
                      prior_terminals=(terminal,), candidate=second,
                      predecessor_pins=pins, successor_pins=successor, expected=expected,
                      equity=mark["equity"], mark_receipt=mark["receipt"],
                      expected_checkpoint_revision=before.revision,
                      expected_policy_receipt=before.policy_receipt,
                      deadline_ns=monotonic_ns() + 60_000_000_000,
                      reconciled=True, marks_verified=True)

        # A missing or altered prior witness cannot prearm a successor.
        for witnesses in ((), ((1, terminal[1], "e" * 64, terminal[3]),)):
            with self.assertRaises(ValueError):
                _commit_next_pinned_v3_observation(registry, **(inputs | dict(prior_terminals=witnesses)))
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), original)

        if mode == "owner-successive-competing":
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier
            from alphora._segment_receipt_persistence_v3 import (
                _stage_v3_positive_observation_locked,
            )

            # Construct a distinct, valid successor from the same predecessor.
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA recursive_triggers=ON")
                db.execute("BEGIN IMMEDIATE")
                other_mark = mark | dict(equity=D("99000.02"), receipt="e" * 64)
                other_after = SessionEquityCheckpoint(db)._observe_in_transaction(**other_mark)
                other_content = _financial_state_evidence_locked(
                    db, catalog, domain="receipt-content-v3")[0]
                other_economics = _financial_state_evidence_locked(
                    db, catalog, domain="receipt-economics-v3")[0]
                other = replace(second, instance="mark-2-competing",
                                expected=other_content, economic_expected=other_economics,
                                request_digest="0" * 64)
                other = replace(other, request_digest=_request_digest_v2(other))
                other_pins = pins | dict(pinned_revision=2, pinned_head=other_content,
                    pinned_economic_head=other_economics,
                    pinned_chain=_frame(("alphora-segment-chain-v3", pins["pinned_chain"],
                                         "observation-or-order-v2", astuple(other))))
                db.execute("INSERT INTO main.financial_operation_receipts_v3 VALUES (?,?,?)",
                           (2, other.instance, _encode(other)))
                other_expected = _financial_state_evidence_locked(db, catalog)[0]
                db.rollback()

            rival = inputs | dict(candidate=other, successor_pins=other_pins,
                                  expected=other_expected, equity=other_mark["equity"],
                                  mark_receipt=other_mark["receipt"])
            self.assertNotEqual(expected, other_expected)
            self.assertNotEqual(after, other_after)
            # Verify both candidates stage independently before the race.
            for request in (inputs, rival):
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA recursive_triggers=ON")
                    db.execute("BEGIN IMMEDIATE")
                    _stage_v3_positive_observation_locked(
                        db, catalog, candidate=request["candidate"],
                        predecessor_pins=pins, successor_pins=request["successor_pins"],
                        pinned_full_prior=original[10], pinned_full_expected=request["expected"],
                        equity=request["equity"], mark_receipt=request["mark_receipt"],
                        expected_checkpoint_revision=before.revision,
                        expected_policy_receipt=before.policy_receipt,
                        reconciled=True, marks_verified=True)
                    self.assertEqual(_financial_state_evidence_locked(db, catalog)[0],
                                     request["expected"])
                    db.rollback()

            ready = Barrier(2)
            def admit(request):
                ready.wait(timeout=10)
                try:
                    return _commit_next_pinned_v3_observation(registry, **request)
                except ValueError:
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = [pool.submit(admit, request) for request in (inputs, rival)]
                outcomes = [attempt.result(timeout=30) for attempt in attempts]
            self.assertEqual(sum(value is not None for value in outcomes), 1)
            index = next(i for i, value in enumerate(outcomes) if value is not None)
            winner, loser = (inputs, rival) if index == 0 else (rival, inputs)
            consumed = outcomes[index]
            self.assertEqual(consumed[9:], (1, original[10], consumed[11],
                                            winner["expected"], 1))
            with self.assertRaises(ValueError):
                _finalize_next_pinned_v3_observation(registry, **loser)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
            result = _finalize_next_pinned_v3_observation(registry, **winner)
            self.assertEqual(result[9:], (2, winner["expected"], None, None, 0))
            self.assertEqual(_confirm_next_pinned_v3_observation(registry, **winner), result)
            with self.assertRaises(ValueError):
                _confirm_next_pinned_v3_observation(registry, **loser)
            for request in (winner, loser):
                with self.assertRaises(ValueError):
                    _commit_next_pinned_v3_observation(registry, **request)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), result)
                self.assertEqual(db.execute(
                    "SELECT * FROM veto_registry_v3_terminal ORDER BY revision").fetchall(),
                    [terminal, (2, consumed[11], original[10], winner["expected"])])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            with closing(sqlite3.connect(authority)) as db:
                self.assertEqual(db.execute("SELECT state,token FROM veto_prepare_v2").fetchone(),
                                 ("CLEAR", None))
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_financial_state_evidence_locked(db, catalog)[0],
                                 winner["expected"])
                self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction(),
                                 after if index == 0 else other_after)
                self.assertEqual(_segment_history_locked(db, catalog, pins=winner["successor_pins"]),
                                 (first, winner["candidate"]))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                db.rollback()
            return

        if mode in ("owner-successive-financial-before", "owner-successive-financial-after",
                    "owner-successive-loss-before", "owner-successive-loss-after"):
            from multiprocessing import get_context
            is_loss = "-loss-" in mode
            after_cut = mode.endswith("-after")
            cut = ("after-" if after_cut else "before-") + ("loss" if is_loss else "financial")
            if is_loss:
                inputs = inputs | dict(equity=D("98000"))
            child = get_context("spawn").Process(
                target=_die_during_successor_financial, args=(registry, inputs, cut))
            child.start()
            try:
                child.join(30)
                self.assertEqual(child.exitcode, 77)
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(10)
                child.close()

            # Durable quarantine must already exist even if financial DML
            # rolled back, or the independent LOSS latch was not published.
            with closing(sqlite3.connect(registry)) as db:
                pending = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                self.assertEqual(pending[9:11], (1, original[10]))
                self.assertTrue(pending[11].startswith("v3-observation-"))
                self.assertEqual(pending[12:], (None, 0) if is_loss else (expected, 1))
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal").fetchall(),
                                 [terminal])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            with closing(sqlite3.connect(authority)) as db:
                veto = db.execute("SELECT state,token FROM veto_prepare_v2").fetchone()
                if is_loss and after_cut:
                    self.assertEqual(veto, ("PENDING", pending[5]))
                    self.assertTrue(pending[5].startswith("v3-loss-"))
                else:
                    self.assertEqual(veto, ("CLEAR", None))
                    self.assertIsNone(pending[5])
            with self.assertRaises(ValueError):
                _commit_next_pinned_v3_observation(registry, **inputs)
            with self.assertRaises(ValueError):
                _confirm_next_pinned_v3_observation(registry, **inputs)

            committed = not is_loss and after_cut
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_financial_state_evidence_locked(db, catalog)[0],
                                 expected if committed else original[10])
                self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction(),
                                 after if committed else before)
                self.assertEqual(_segment_history_locked(db, catalog, pins=successor if committed else pins),
                                 (first, second) if committed else (first,))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                db.rollback()
            if committed:
                result = _finalize_next_pinned_v3_observation(registry, **inputs)
                self.assertEqual(result[9:], (2, expected, None, None, 0))
                self.assertEqual(_confirm_next_pinned_v3_observation(registry, **inputs), result)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal ORDER BY revision").fetchall(),
                                     [terminal, (2, pending[11], original[10], expected)])
            else:
                with self.assertRaises(ValueError):
                    _finalize_next_pinned_v3_observation(registry, **inputs)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), pending)
            # Recovery must not mutate the financial successor or replay DML.
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(_financial_state_evidence_locked(db, catalog)[0],
                                 expected if committed else original[10])
                db.rollback()
            return

        if mode == "owner-successive-loss":
            inputs = inputs | dict(equity=D("98000"))
            with self.assertRaises(_V3ObservedLoss):
                _commit_next_pinned_v3_observation(registry, **inputs)
            with self.assertRaises(ValueError):
                _finalize_next_pinned_v3_observation(registry, **inputs)
            with closing(sqlite3.connect(authority)) as db:
                self.assertEqual(db.execute("SELECT state FROM veto_prepare_v2").fetchone(), ("PENDING",))
            with closing(sqlite3.connect(registry)) as db:
                self.assertIsNotNone(db.execute("SELECT veto FROM veto_registry_v3").fetchone()[0])
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal").fetchall(), [terminal])
            expected, successor, after = original[10], pins, before
        else:
            consumed = _commit_next_pinned_v3_observation(registry, **inputs)
            self.assertEqual(consumed[9:], (1, original[10], consumed[11], expected, 1))
            # A valid-looking change to a stored earlier witness must not
            # be accepted merely because the current registry and financial
            # commitments are intact. Retain the original independent pins.
            altered_token = terminal[1][:-1] + ("0" if terminal[1][-1] != "0" else "1")
            with closing(sqlite3.connect(registry)) as db:
                db.execute("UPDATE veto_registry_v3_terminal SET operation=? WHERE revision=1",
                           (altered_token,))
                db.commit()
            try:
                with self.assertRaises(ValueError):
                    _finalize_next_pinned_v3_observation(registry, **inputs)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
                    self.assertEqual(db.execute("SELECT count(*) FROM veto_registry_v3_terminal").fetchone(), (1,))
            finally:
                # Restore the synthetic test fixture, not a recovery procedure.
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3_terminal SET operation=? WHERE revision=1",
                               (terminal[1],))
                    db.commit()

            if mode.startswith("owner-successive-crash-"):
                from multiprocessing import get_context
                after_commit = mode.endswith("-after")
                child = get_context("spawn").Process(
                    target=_die_during_terminal, args=(registry, inputs, after_commit))
                child.start()
                try:
                    child.join(30)
                    self.assertEqual(child.exitcode, 77)
                finally:
                    if child.is_alive():
                        child.kill()
                        child.join(10)
                    child.close()
                if after_commit:
                    with self.assertRaises(ValueError):
                        _finalize_next_pinned_v3_observation(registry, **inputs)
                    result = _confirm_next_pinned_v3_observation(registry, **inputs)
                else:
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), consumed)
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal").fetchall(),
                                         [terminal])
                    with self.assertRaises(ValueError):
                        _confirm_next_pinned_v3_observation(registry, **inputs)
                    result = _finalize_next_pinned_v3_observation(registry, **inputs)
            else:
                from concurrent.futures import ThreadPoolExecutor
                from threading import Barrier
                ready = Barrier(2)
                def compete():
                    ready.wait(timeout=10)
                    try:
                        return _finalize_next_pinned_v3_observation(registry, **inputs)
                    except ValueError:
                        return None
                with ThreadPoolExecutor(max_workers=2) as pool:
                    attempts = [pool.submit(compete) for _ in range(2)]
                    outcomes = [attempt.result(timeout=30) for attempt in attempts]
                self.assertEqual(sum(value is None for value in outcomes), 1)
                result = next(value for value in outcomes if value is not None)
            self.assertEqual(result[9:], (2, expected, None, None, 0))
            self.assertEqual(_confirm_next_pinned_v3_observation(registry, **inputs), result)
            with closing(sqlite3.connect(registry)) as db:
                db.execute("UPDATE veto_registry_v3_terminal SET operation=? WHERE revision=1",
                           (altered_token,))
                db.commit()
            try:
                with self.assertRaises(ValueError):
                    _confirm_next_pinned_v3_observation(registry, **inputs)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), result)
            finally:
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("UPDATE veto_registry_v3_terminal SET operation=? WHERE revision=1",
                               (terminal[1],))
                    db.commit()
            with self.assertRaises(ValueError):
                _finalize_next_pinned_v3_observation(registry, **inputs)
            with closing(sqlite3.connect(registry)) as db:
                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3_terminal ORDER BY revision").fetchall(),
                                 [terminal, (2, consumed[11], original[10], expected)])
        with self.assertRaises(ValueError):
            _commit_next_pinned_v3_observation(registry, **inputs)
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(_financial_state_evidence_locked(db, catalog)[0], expected)
            self.assertEqual(SessionEquityCheckpoint(db)._snapshot_in_transaction(), after)
            self.assertEqual(_segment_history_locked(db, catalog, pins=successor),
                             (first,) if mode == "owner-successive-loss" else (first, second))
            db.rollback()

