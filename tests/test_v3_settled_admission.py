"""V3 + settled checkpoint + local reservation composition, synthetic only.

No manager/dispatch, runtime enrollment or authenticated marks. Restricted
first-admission accounting recovery is exercised, not operational recovery.
The reference successor is produced on a separate synthetic store; this
tests integration of existing invariants, not independent financial economics.
"""
from contextlib import closing
from decimal import Decimal as D
from functools import partial
from pathlib import Path
import multiprocessing
import os
import sqlite3
import tempfile
import unittest

from alphora._financial_genesis import _create_financial_store
from alphora._financial_connection_policy import _open_enrolled_financial_connection
from alphora._financial_transaction import FinancialTransactionError
from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora._financial_operation_registry import (
    _OPERATION_DDL, _StagedCommitFence, _prearm_operation, _stage_expected,
    _prearm_pinned_operation, _publish_loss,
)
from alphora._financial_operation_finalization import _finalize_committed_operation
from alphora._financial_operation_receipt import (
    _append_receipt_locked, _receipt_history_locked,
)
from alphora._financial_preflight import (
    _checkpoint_evidence_locked, _financial_state_commitment_locked,
    _reference_financial_catalog, _verified_settled_financial_write,
)
from alphora._local_full_buy import _local_settlement_scope
from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.session_equity import SessionEquityCheckpoint
from alphora.risk import BuyProposal, PaperAccount
from alphora.reservations import OfflineReservations
from alphora.orders import OrderLedger

import test_checkpoint_admission_pin_regressions as fixture

GENESIS = dict(session_id=fixture.SESSION, venue_config=fixture.CONFIG,
               checkpoint_opening_receipt=fixture.OPENING, receipt_bearing=True)
IDENTITY = dict(portfolio="portfolio", authority="authority", epoch="epoch")
REQUEST = "d" * 64


def commitment(db, catalog):
    db.execute("BEGIN")
    try:
        return _financial_state_commitment_locked(db, catalog)
    finally:
        db.execute("ROLLBACK")


def owner(db, parts, pin, fence=None):
    reads, tables = _local_settlement_scope(*parts)
    return _verified_settled_financial_write(
        db, reads, tables, session_id=fixture.SESSION, venue_config=fixture.CONFIG,
        settled_policy_revision="r1", checkpoint_pin=pin, commit_fence=fence)


def _synthetic_clear_observation(scope):
    # Synthetic fixture only; deliberately not an authentication provider.
    return scope, True


def _die_after_external_retirement(raw, trust_root):
    from unittest.mock import patch
    from alphora._enrolled_synthetic_launcher import launch_enrolled_first_fixture
    with patch("alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture",
               side_effect=lambda *a, **kw: os._exit(79)):
        launch_enrolled_first_fixture(raw, trust_root=trust_root)
    raise AssertionError("fixture was not reached after durable retirement")


def _die_during_pinned_observation(scope):
    # The actual owner calls this only after acknowledged durable prearm.
    os._exit(79)


def _die_after_pinned_financial_commit(registry, call):
    """Fresh interpreter exits before the registry finalizer, with no cleanup."""
    from unittest.mock import patch
    from alphora._pinned_local_admission import _admit_pinned_first_buy
    with patch("alphora._pinned_local_admission._finalize_committed_operation",
               side_effect=lambda *a, **kw: os._exit(79)):
        _admit_pinned_first_buy(registry, **call)
    raise AssertionError("financial commit did not reach the intended crash cut")


def _cold_pinned_recovery(registry, recovery, expected_final):
    """Use the original parent-supplied pins, never reconstruct from either DB."""
    from alphora._pinned_local_admission import _recover_pinned_first_buy
    if _recover_pinned_first_buy(registry, **recovery) != expected_final:
        raise AssertionError("cold recovery returned an unexpected authority row")


def _die_after_unpublished_pinned_loss(registry, pin):
    """A real child observes a synthetic LOSS but cannot commit its veto."""
    from alphora._financial_operation_registry import _publish_pinned_loss
    try:
        _publish_pinned_loss(registry, expected_row=pin, token="unpublished-loss")
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
            os._exit(79)
        raise
    raise AssertionError("LOSS unexpectedly published while registry locked")


def _die_after_prearmed_authority_contention(registry, pin, catalog):
    """A real child observes LOSS only after durable registry prearm."""
    from time import monotonic_ns
    from alphora._financial_operation_registry import _observe_after_pinned_prearm
    with closing(sqlite3.connect(pin[3], isolation_level=None)) as blocker:
        def observe():
            # The first independent veto write will be blocked, but the
            # registry must already be durably PENDING.
            with closing(sqlite3.connect(registry)) as db:
                assert db.execute("SELECT * FROM veto_registry_v3").fetchone() == (
                    pin[:11] + ("observe-loss", None, 0))
            blocker.execute("BEGIN IMMEDIATE")
            return False

        try:
            _observe_after_pinned_prearm(
                registry, expected_row=pin, expected_catalog=catalog,
                operation="observe-loss", loss_token="loss",
                observe=observe, deadline_ns=monotonic_ns() + 10_000_000_000)
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY and blocker.in_transaction:
                os._exit(79)
            raise
    raise AssertionError("expected authority contention after observation")


class V3SettledAdmissionTests(unittest.TestCase):
    def _spawn_pinned_worker(self, target, args, *, exitcode):
        process = multiprocessing.get_context("spawn").Process(target=target, args=args)
        process.start()
        try:
            process.join(30)
            self.assertFalse(process.is_alive(), "pinned worker did not finish")
            self.assertEqual(process.exitcode, exitcode)
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()


    def test_idle_registry_unpublished_loss_must_deny_distinct_pinned_admission(self):
        # Required safety regression, expected RED until independent monitor
        # authority is integrated. Do not skip or convert to expectedFailure.
        # No dispatch or financial mutation: exercise real pinned prearm only.
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                store = Path(tmp) / "financial.db"
                registry = Path(tmp) / "registry.db"
                authority = Path(tmp) / "authority.db"
                _create_financial_store(store, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                    original = tuple(db.iterdump())
                with closing(sqlite3.connect(authority)) as db:
                    db.execute(_REGISTERED_DDL)
                    db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                    db.commit()
                stat = store.stat()
                pin = (1, "portfolio", "authority", str(authority), "epoch",
                       None, str(store), stat.st_dev, stat.st_ino, 0,
                       prior, None, None, 0)
                with closing(sqlite3.connect(registry, isolation_level=None)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                     (journal.lower(),))
                    db.execute(_OPERATION_DDL)
                    db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               pin)
                    db.execute("BEGIN IMMEDIATE")
                    self._spawn_pinned_worker(_die_after_unpublished_pinned_loss,
                                              (registry, pin), exitcode=79)
                    db.execute("ROLLBACK")
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     pin)
                with closing(sqlite3.connect(authority)) as db:
                    self.assertEqual(db.execute(
                        "SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                        (1, "PENDING", "unpublished-loss"))
                # The old CLEAR pin is now stale as observation authority.
                # A fresh contender must not infer permission from that row.
                try:
                    with self.assertRaises(ValueError, msg="unpublished LOSS must deny new prearm"):
                        _prearm_pinned_operation(
                            registry, expected_row=pin, expected_catalog=catalog,
                            operation="distinct-buy")
                finally:
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), prior)
                        self.assertEqual(tuple(db.iterdump()), original)

    def test_observation_prearm_precedes_callback_and_never_releases_pending(self):
        from time import monotonic_ns
        from alphora._financial_operation_registry import (
            _observe_after_pinned_prearm, _publish_pinned_loss,
        )
        for journal in ("DELETE", "WAL"):
            for outcome in ("safe", "loss", "unknown", "exception", "late", "racing-loss", "busy-loss"):
                with (self.subTest(journal=journal, outcome=outcome),
                      tempfile.TemporaryDirectory() as tmp):
                    store, registry, authority = (
                        Path(tmp) / name for name in
                        ("financial.db", "registry.db", "authority.db"))
                    _create_financial_store(store, **GENESIS)
                    catalog = _reference_financial_catalog(**GENESIS)
                    with closing(fixture.connect(store, journal)) as db:
                        prior = commitment(db, catalog)
                        original = tuple(db.iterdump())
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    stat = store.stat()
                    pin = (1, "portfolio", "authority", str(authority), "epoch",
                           None, str(store), stat.st_dev, stat.st_ino, 0, prior,
                           None, None, 0)
                    with closing(sqlite3.connect(registry, isolation_level=None)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   pin)
                    pending = pin[:11] + ("observe-buy", None, 0)
                    calls = []
                    blocker = sqlite3.connect(registry, isolation_level=None)
                    deadline = monotonic_ns() + 10_000_000_000

                    def observe():
                        calls.append(True)
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                             pending)
                        if outcome == "exception":
                            raise RuntimeError("observation unavailable")
                        if outcome == "racing-loss":
                            _publish_pinned_loss(registry, expected_row=pending, token="loss")
                        if outcome == "busy-loss":
                            blocker.execute("BEGIN IMMEDIATE")
                            return False
                        if outcome == "late":
                            # Deterministic expired clock after durable prearm.
                            clock.return_value = deadline
                        return {"loss": False, "unknown": None}.get(outcome, True)

                    from unittest.mock import patch
                    try:
                        with patch("time.monotonic_ns", wraps=monotonic_ns) as clock:
                            kwargs = dict(expected_row=pin, expected_catalog=catalog,
                                          operation="observe-buy", loss_token="loss",
                                          observe=observe, deadline_ns=deadline)
                            if outcome == "safe":
                                self.assertEqual(_observe_after_pinned_prearm(registry, **kwargs),
                                                 pending)
                            else:
                                expected_error = (RuntimeError if outcome == "exception"
                                                  else sqlite3.OperationalError if outcome == "busy-loss"
                                                  else ValueError)
                                with self.assertRaises(expected_error):
                                    _observe_after_pinned_prearm(registry, **kwargs)
                            if blocker.in_transaction:
                                blocker.execute("ROLLBACK")
                            with self.assertRaises(ValueError):
                                _prearm_pinned_operation(registry, expected_row=pin,
                                                         expected_catalog=catalog,
                                                         operation="distinct-buy")
                    finally:
                        blocker.close()
                    self.assertEqual(calls, [True])
                    expected = (pending[:5] + ("loss",) + pending[6:]
                                if outcome in ("loss", "racing-loss") else pending)
                    with closing(sqlite3.connect(registry)) as db:
                        self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                         expected)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), prior)
                        self.assertEqual(tuple(db.iterdump()), original)

    def test_first_authority_write_contention_after_prearm_survives_death(self):
        # Restricted synchronous owner only. Not proof of authenticated
        # monitor authority or safety of unprearmed publication.
        from time import monotonic_ns
        from alphora._financial_operation_registry import _observe_after_pinned_prearm
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                store, registry, authority = (
                    Path(tmp) / name for name in
                    ("financial.db", "registry.db", "authority.db"))
                _create_financial_store(store, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                    original = tuple(db.iterdump())
                with closing(sqlite3.connect(authority, isolation_level=None)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                     (journal.lower(),))
                    db.execute(_REGISTERED_DDL)
                    db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                stat = store.stat()
                pin = (1, "portfolio", "authority", str(authority), "epoch",
                       None, str(store), stat.st_dev, stat.st_ino, 0,
                       prior, None, None, 0)
                with closing(sqlite3.connect(registry, isolation_level=None)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute(_OPERATION_DDL)
                    db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               pin)

                # Contention before prearm must prevent observation itself.
                calls = []
                with closing(sqlite3.connect(authority, isolation_level=None)) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(sqlite3.OperationalError) as ctx:
                        _observe_after_pinned_prearm(
                            registry, expected_row=pin, expected_catalog=catalog,
                            operation="blocked-observation", loss_token="loss",
                            observe=lambda: calls.append(True) or False,
                            deadline_ns=monotonic_ns() + 10_000_000_000)
                    self.assertEqual(ctx.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertEqual(calls, [])
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), pin)

                # Now fail the first V2 write after the observation callback.
                # A fresh process dies without cleanup. Only the earlier V3
                # PENDING survives; V2 remains CLEAR.
                self._spawn_pinned_worker(_die_after_prearmed_authority_contention,
                                          (registry, pin, catalog), exitcode=79)
                pending = pin[:11] + ("observe-loss", None, 0)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     pending)
                with closing(sqlite3.connect(authority)) as db:
                    self.assertEqual(db.execute(
                        "SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                        (0, "CLEAR", None))
                with self.assertRaises(ValueError):
                    _prearm_pinned_operation(registry, expected_row=pin,
                                             expected_catalog=catalog,
                                             operation="distinct-buy")
                with closing(fixture.connect(store, journal)) as db:
                    self.assertEqual(commitment(db, catalog), prior)
                    self.assertEqual(tuple(db.iterdump()), original)

    def test_first_full_buy_settlement_predecessor_is_read_only_and_pinned(self):
        from alphora._financial_capacity_reservation import (
            _append_capacity_reservation_locked, _capacity_request_digest,
            _capacity_history_locked,
            _require_first_full_buy_settlement_predecessor_locked,
            _first_full_buy_settlement_request_digest,
            _require_pinned_first_full_buy_settlement_locked,
            _require_staged_first_full_buy_settlement_locked,
        )
        from alphora._settlement_effect_projection import (
            _project_source, _quantity_capacity_evidence,
        )
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                store = Path(tmp) / "financial.db"
                genesis = dict(GENESIS, capacity_bearing=True)
                _create_financial_store(store, **genesis)
                catalog = _reference_financial_catalog(**genesis)
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                    reservation = dict(
                        revision=0, session=fixture.SESSION, policy="r1",
                        order=fixture.OID, attempt="attempt", shares=100,
                        other_receipts=1, other_rows=0, other_bytes=0,
                        max_cell=128, admission_digest="a"*64)
                    request = _capacity_request_digest(
                        **IDENTITY, prior=prior, operation="admit", **reservation)
                    parts = fixture.components(db)
                    reads, tables = _local_settlement_scope(*parts)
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
                            capacity_admission_pins=((), ((1, request),))) as tx:
                        tx.apply("operation_receipt", partial(
                            _append_receipt_locked, db, catalog, **IDENTITY,
                            revision=0, prior=prior, operation="admit",
                            request_digest=request))
                        tx.apply("capacity_reservation", _append_capacity_reservation_locked,
                                 db, catalog, trusted_request_digest=request, **reservation)
                        created, reserved = fixture.admit(tx, parts)
                        self.assertEqual(created.status, "CREATED")
                        self.assertEqual(reserved.reserved_cash, D(5001))
                    committed = commitment(db, catalog)
                with closing(fixture.connect(store, journal)) as db:
                    scope = ("portfolio", "authority", "epoch", fixture.SESSION, "r1")
                    source = ((1, "accept", fixture.OID, "attempt", "ACCEPTED",
                               None, "a"*64),
                              (2, "filled", fixture.OID, "attempt", "FILLED",
                               "fill-1", "b"*64))

                    def evidence(rows=source, quantities=(100, 100), owner=scope,
                                 previous=committed, revision=1):
                        source_pin, _ = _project_source(scope=owner, source=rows)
                        args = dict(scope=owner, revision=revision, prior=previous,
                                    source=rows, trusted_source_digest=source_pin,
                                    quantities=quantities)
                        pin, _ = _quantity_capacity_evidence(**args, prospective=())
                        return dict(args, trusted_capacity_digest=pin,
                                    trusted_admission_request=request)

                    good = evidence()
                    successor_request = _first_full_buy_settlement_request_digest(
                        operation="settle", **good)
                    # Synthetic owner-supplied enrollment and staging evidence.
                    # Deliberately stage a receipt-only successor, not an actual
                    # fill. The admission-only common owner must not commit it
                    # under the reserved settlement token, even with an exact
                    # matching state commitment and independently supplied pin.
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        _append_receipt_locked(
                            db, catalog, **IDENTITY, revision=1, prior=committed,
                            operation="settle", request_digest=successor_request)
                        expected = _financial_state_commitment_locked(db, catalog)
                    finally:
                        db.execute("ROLLBACK")
                    self.assertNotEqual(expected, committed)
                    self.assertEqual(commitment(db, catalog), committed)
                    registry = Path(tmp) / "registry.db"
                    authority = Path(tmp) / "authority.db"
                    with closing(sqlite3.connect(authority)) as auth:
                        auth.execute(_REGISTERED_DDL)
                        auth.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        auth.commit()
                    stat = store.stat()
                    row = (1, "portfolio", "authority", str(authority), "epoch",
                           None, str(store), stat.st_dev, stat.st_ino, 1,
                           committed, "settle", expected, 0)
                    enrollment = row[:5] + row[6:9]
                    with closing(sqlite3.connect(registry)) as reg:
                        reg.execute(_OPERATION_DDL)
                        reg.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    row)
                        reg.commit()

                    def make_fence(pin=successor_request, enrollment_pin=enrollment):
                        return _StagedCommitFence(
                            registry, **IDENTITY, store=store, revision=1,
                            prior=committed, operation="settle", expected=expected,
                            expected_catalog=catalog, trusted_request_digest=pin,
                            expected_enrollment=enrollment_pin)

                    db.execute("BEGIN IMMEDIATE")
                    try:
                        before = _capacity_history_locked(db, catalog)
                        count = db.total_changes
                        self.assertEqual(_require_first_full_buy_settlement_predecessor_locked(
                            db, catalog, **good), before)
                        for bad in (
                                dict(good, trusted_admission_request="0"*64),
                                dict(good, trusted_source_digest="0"*64),
                                dict(good, trusted_capacity_digest="0"*64),
                                evidence(quantities=(99, 99)),
                                evidence(previous=prior),
                                evidence(revision=2),
                                evidence(owner=scope[:-1]+("other-policy",)),
                                dict(good, source=(source[0], source[1][:3]+("other-attempt",)+source[1][4:])),
                                evidence(rows=(source[0], source[1][:4]+("PARTIAL_FILL",)+source[1][5:]),
                                         quantities=(100, 99))):
                            with self.subTest(bad=bad), self.assertRaises(ValueError):
                                _require_first_full_buy_settlement_predecessor_locked(
                                    db, catalog, **bad)
                        successor_request = _first_full_buy_settlement_request_digest(
                            operation="settle", **good)
                        self.assertNotEqual(successor_request, request)
                        self.assertEqual(_require_pinned_first_full_buy_settlement_locked(
                            db, catalog, operation="settle",
                            trusted_request_digest=successor_request, **good), before)
                        # Changing even internally consistent source economics
                        # must fail against the original independent request pin.
                        changed_source = evidence(rows=(
                            source[0], source[1][:-1]+("c"*64,)))
                        for op, pin, supplied in (
                                ("other-operation", successor_request, good),
                                ("settle", request, good),
                                ("settle", successor_request, changed_source),
                                ("settle", successor_request,
                                 dict(good, trusted_admission_request="0"*64)),
                                ("settle", successor_request, evidence(quantities=(99, 99)))):
                            with self.assertRaises(ValueError):
                                _require_pinned_first_full_buy_settlement_locked(
                                    db, catalog, operation=op,
                                    trusted_request_digest=pin, **supplied)
                        # Even a new matching digest cannot replace the
                        # financial predecessor's original admission evidence.
                        wrong_admission = dict(good, trusted_admission_request="0"*64)
                        with self.assertRaises(ValueError):
                            _require_pinned_first_full_buy_settlement_locked(
                                db, catalog, operation="settle",
                                trusted_request_digest=_first_full_buy_settlement_request_digest(
                                    operation="settle", **wrong_admission), **wrong_admission)
                        # An arbitrary operation cannot mint a fresh typed pin.
                        with self.assertRaises(ValueError):
                            _first_full_buy_settlement_request_digest(
                                operation="other-operation", **good)
                        fence = make_fence()
                        with self.assertRaises(ValueError):
                            _require_staged_first_full_buy_settlement_locked(
                                db, catalog, fence=fence,
                                trusted_request_digest=successor_request, **good)
                        fence._require_unconsumed(db)
                        self.assertEqual(_require_staged_first_full_buy_settlement_locked(
                            db, catalog, fence=fence,
                            trusted_request_digest=successor_request, **good), before)
                        for bad_fence in (make_fence("0"*64),
                                          make_fence(enrollment_pin=None)):
                            bad_fence._require_unconsumed(db)
                            with self.assertRaises(ValueError):
                                _require_staged_first_full_buy_settlement_locked(
                                    db, catalog, fence=bad_fence,
                                    trusted_request_digest=successor_request, **good)
                        for changed in (changed_source, evidence(previous=prior),
                                        evidence(owner=scope[:-1]+("other-policy",))):
                            with self.assertRaises(ValueError):
                                _require_staged_first_full_buy_settlement_locked(
                                    db, catalog, fence=fence,
                                    trusted_request_digest=successor_request, **changed)
                        self.assertFalse(fence._used)
                        with closing(sqlite3.connect(registry)) as reg:
                            self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                             row)
                        self.assertEqual(db.total_changes, count)
                        self.assertEqual(_capacity_history_locked(db, catalog), before)
                        self.assertEqual(_financial_state_commitment_locked(db, catalog), committed)
                    finally:
                        db.execute("ROLLBACK")
                    with self.assertRaises(ValueError):
                        _require_first_full_buy_settlement_predecessor_locked(
                            db, catalog, **good)

                    # A fresh, eligible fence with a real receipt-only expected
                    # commitment must still be rejected by the existing owner.
                    # No caller callback, receipt append or attempt consumption.
                    pin = fixture.pin(db)
                    reads, tables = _local_settlement_scope(*fixture.components(db))
                    fresh = make_fence()
                    dump = tuple(db.iterdump())
                    changes = db.total_changes
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_TYPED_SETTLEMENT_REQUIRED"):
                        with _verified_settled_financial_write(
                                db, reads, tables, session_id=fixture.SESSION,
                                venue_config=fixture.CONFIG, settled_policy_revision="r1",
                                checkpoint_pin=pin, commit_fence=fresh,
                                capacity_admission_pins=(((1, request),), ((1, request),))):
                            self.fail("Admission-only owner yielded for settlement")
                    self.assertFalse(db.in_transaction)
                    self.assertFalse(fresh._used)
                    self.assertEqual(db.total_changes, changes)
                    self.assertEqual(tuple(db.iterdump()), dump)
                    self.assertEqual(commitment(db, catalog), committed)
                    with closing(sqlite3.connect(registry)) as reg:
                        self.assertEqual(reg.execute("SELECT * FROM veto_registry_v3").fetchone(), row)

    def test_reserved_settlement_rejects_receipt_only_store(self):
        # The generic V3 owner also supports a receipt-only catalog without
        # capacity reservations. The reserved settlement token is not a
        # valid operation there either, even with an exact staged successor.
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store, reference, registry, authority = (root / name for name in
                    ("financial.db", "reference.db", "registry.db", "authority.db"))
                _create_financial_store(store, **GENESIS)
                _create_financial_store(reference, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                args = dict(**IDENTITY, revision=0, prior=prior,
                            operation="settle", request_digest=REQUEST)
                with closing(fixture.connect(reference, journal)) as db:
                    self.assertEqual(commitment(db, catalog), prior)
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        _append_receipt_locked(db, catalog, **args)
                        expected = _financial_state_commitment_locked(db, catalog)
                    finally:
                        db.rollback()
                self.assertNotEqual(expected, prior)
                with closing(sqlite3.connect(authority)) as db:
                    db.execute(_REGISTERED_DDL)
                    db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                    db.commit()
                stat = store.stat()
                enrollment = (1, "portfolio", "authority", str(authority), "epoch",
                              None, str(store), stat.st_dev, stat.st_ino, 0,
                              prior, None, None, 0)
                with closing(sqlite3.connect(registry)) as db:
                    db.execute("PRAGMA journal_mode=" + journal)
                    db.execute(_OPERATION_DDL)
                    db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               enrollment)
                    db.commit()
                op = dict(**IDENTITY, store=store, revision=0, prior=prior,
                          operation="settle")
                _prearm_pinned_operation(registry, expected_row=enrollment,
                                         expected_catalog=catalog, operation="settle")
                _stage_expected(registry, **op, expected=expected)
                with closing(sqlite3.connect(registry)) as db:
                    row = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                with closing(fixture.connect(store, journal)) as db:
                    fence = _StagedCommitFence(
                        registry, **op, expected=expected, expected_catalog=catalog,
                        trusted_request_digest=REQUEST)
                    parts, pin = fixture.components(db), fixture.pin(db)
                    dump, changes = tuple(db.iterdump()), db.total_changes
                    with self.assertRaisesRegex(ValueError, "FINANCIAL_TYPED_SETTLEMENT_REQUIRED"):
                        with owner(db, parts, pin, fence):
                            self.fail("Receipt-only owner yielded for settlement")
                    self.assertFalse(db.in_transaction)
                    self.assertFalse(fence._used)
                    self.assertEqual(db.total_changes, changes)
                    self.assertEqual(tuple(db.iterdump()), dump)
                    self.assertEqual(commitment(db, catalog), prior)
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                     row)

    def test_receipt_precedes_admission_and_late_loss_rolls_back_both(self):
        self._exercise_receipt_admission(enrolled=False)

    def test_enrolled_connection_composes_with_v3_admission_and_late_loss(self):
        # Exercise the production connection factory, not only the fixture's
        # SQLite connection. Enrollment is still synthetic; no manager wiring.
        self._exercise_receipt_admission(enrolled=True)

    def _exercise_receipt_admission(self, *, enrolled):
        for journal in ("DELETE", "WAL"):
            for loss in (False, True):
                with self.subTest(journal=journal, loss=loss), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    store, reference, registry, authority = (root / name for name in
                        ("financial.db", "reference.db", "registry.db", "authority.db"))
                    _create_financial_store(store, **GENESIS)
                    _create_financial_store(reference, **GENESIS)
                    catalog = _reference_financial_catalog(**GENESIS)
                    with closing(fixture.connect(store, journal)) as db:
                        prior = commitment(db, catalog)
                    args = dict(**IDENTITY, revision=0, prior=prior, operation="op",
                                request_digest=REQUEST)
                    # Synthetic independently staged successor. The canonical
                    # existing primitives run on a separate disposable store.
                    with closing(fixture.connect(reference, journal)) as db:
                        self.assertEqual(commitment(db, catalog), prior)
                        parts = fixture.components(db)
                        reads, tables = _local_settlement_scope(*parts)
                        checkpoint = SessionEquityCheckpoint(db)
                        reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
                        tables["session_checkpoint"] = (
                            "session_equity_checkpoint", "session_equity_marks",
                            "session_equity_halt_events")
                        reads["operation_receipt"] = lambda: _receipt_history_locked(db, catalog)
                        tables["operation_receipt"] = ("financial_operation_receipts_v1",)
                        with _scoped_financial_write(db, reads, tables) as tx:
                            receipt = tx.apply("operation_receipt", partial(
                                _append_receipt_locked, db, catalog, **args))
                            created, reserved = fixture.admit(tx, parts)
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(reserved.reserved_cash, D(5001))
                            expected = tx.check(_financial_state_commitment_locked, db, catalog)
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    stat = store.stat()
                    # Fixture-owned enrollment pin, captured before any registry operation.
                    enrollment = (1, "portfolio", "authority", str(authority), "epoch", None,
                                  str(store), stat.st_dev, stat.st_ino, 0, prior, None, None, 0)
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   enrollment)
                        db.commit()
                    op = dict(**IDENTITY, store=store, revision=0, prior=prior, operation="op")
                    if enrolled:
                        # Wrong independently supplied revision must not prearm or
                        # mutate the financial store. These are synthetic pins.
                        wrong = enrollment[:9] + (1,) + enrollment[10:]
                        with self.assertRaisesRegex(ValueError, "FINANCIAL_OPERATION_REGISTRY_UNVERIFIED"):
                            _prearm_pinned_operation(registry, expected_row=wrong,
                                                     expected_catalog=catalog, operation="op")
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(), enrollment)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(commitment(db, catalog), prior)
                        armed = _prearm_pinned_operation(registry, expected_row=enrollment,
                                                         expected_catalog=catalog, operation="op")
                        self.assertEqual(armed, enrollment[:11] + ("op", None, 0))
                    else:
                        _prearm_operation(registry, **op)
                    _stage_expected(registry, **op, expected=expected)
                    # Use the previously enrolled file identity, not a fresh
                    # stat of the candidate at the point of admission.
                    target = (_open_enrolled_financial_connection(
                        str(store), device=stat.st_dev, inode=stat.st_ino)
                        if enrolled else closing(fixture.connect(store, journal)))
                    with target as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        if enrolled:
                            self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone(), (0,))
                        pin = fixture.pin(db)
                        parts = fixture.components(db)
                        # A receipt-bearing store must not fall back to legacy.
                        with self.assertRaisesRegex(ValueError, "FINANCIAL_STORE_SCHEMA_MISMATCH"):
                            with owner(db, parts, pin):
                                self.fail("receipt store yielded without V3 fence")
                        self.assertEqual(commitment(db, catalog), prior)
                        fence = _StagedCommitFence(
                            registry, **op, expected=expected, expected_catalog=catalog,
                            trusted_request_digest=REQUEST)

                        def attempt():
                            with owner(db, parts, pin, fence) as tx:
                                self.assertEqual(tx.check(_receipt_history_locked, db, catalog),
                                                 (receipt,))
                                created, reserved = fixture.admit(tx, parts)
                                self.assertEqual(created.status, "CREATED")
                                self.assertEqual(reserved.reserved_cash, D(5001))
                                if loss:
                                    _publish_loss(registry, **IDENTITY, token="loss")

                        if loss:
                            with self.assertRaises(ValueError):
                                attempt()
                        else:
                            attempt()
                        self.assertFalse(db.in_transaction)
                    with closing(fixture.connect(store, journal)) as db:
                        self.assertEqual(commitment(db, catalog), prior if loss else expected)
                        for table in ("orders", "buy_intents", "financial_operation_receipts_v1"):
                            self.assertEqual(db.execute("SELECT COUNT(*) FROM main." + table).fetchone(),
                                             (0 if loss else 1,))
                    if loss:
                        with closing(sqlite3.connect(registry)) as db:
                            state = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                        self.assertEqual(state[5], "loss")
                        self.assertEqual(state[9:], (0, prior, "op", expected, 0))
                    else:
                        final = _finalize_committed_operation(
                            registry, store=store, expected_catalog=catalog,
                            expected=expected, **args)
                        self.assertEqual(final[9:], (1, expected, None, None, 0))

    def test_receipt_store_rejects_legacy_public_writers(self):
        # The protected schema must never accept an unreceipted legacy
        # book or ledger write, even at empty genesis. Read-only access
        # remains possible for the internal components. No adapter calls.
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                store = Path(tmp) / "financial.db"
                _create_financial_store(store, **GENESIS)
                catalog = _reference_financial_catalog(**GENESIS)
                with closing(fixture.connect(store, journal)) as db:
                    prior = commitment(db, catalog)
                    book, ledger, _venue = fixture.components(db)
                    acct = PaperAccount(D(100000), D(100000), D(100000),
                                        D(0), fixture.SESSION)
                    proposal = BuyProposal("SPY", D(100), D(50), D(48))
                    for call in (
                            book.begin_reconciliation,
                            lambda: book.finish_reconciliation(None, fatal=True),
                            lambda: book.reserve_buy(fixture.OID, acct, proposal,
                                                     reconciled=True),
                            lambda: ledger.create(fixture.OID, symbol="SPY",
                                                  side="BUY", qty=100,
                                                  limit_price=D(50), stop_price=D(48),
                                                  now=fixture.NOW)):
                        with self.assertRaisesRegex(ValueError,
                                                    "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                            call()
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(commitment(db, catalog), prior)
                    for reduce_only in (False, True):
                        with self.assertRaisesRegex(ValueError,
                                                    "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                            with book.local_dispatch_fence(reduce_only=reduce_only):
                                self.fail("legacy dispatch fence yielded")
                        self.assertFalse(db.in_transaction)
                    self.assertEqual(book.snapshot().reserved_cash, D(0))
                    self.assertIsNone(ledger.get(fixture.OID))
                    self.assertEqual(commitment(db, catalog), prior)
                with closing(fixture.connect(store, journal)) as db:
                    self.assertEqual(commitment(db, catalog), prior)


    def test_protected_constructor_rejection_preserves_journal_mode(self):
        for journal in ("DELETE", "WAL"):
            for populated in (False, True):
                with self.subTest(journal=journal, populated=populated), tempfile.TemporaryDirectory() as tmp:
                    store = Path(tmp) / "financial.db"
                    # Deliberately malformed namespace: even its mere presence
                    # reserves the database for the protected owner.
                    with closing(sqlite3.connect(store)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(),
                                         (journal.lower(),))
                        db.execute("CREATE TABLE FINANCIAL_OPERATION_RECEIPTS_V1 (marker TEXT)")
                        if populated:
                            db.execute("INSERT INTO FINANCIAL_OPERATION_RECEIPTS_V1 VALUES ('evidence')")
                        db.commit()
                    for constructor in (OfflineReservations, OrderLedger):
                        with self.assertRaisesRegex(ValueError, "PROTECTED_FINANCIAL_OWNER_REQUIRED"):
                            constructor(store, session_id=fixture.SESSION)
                        with closing(sqlite3.connect(store)) as db:
                            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                             (journal.lower(),))
                            self.assertEqual(db.execute("SELECT marker FROM FINANCIAL_OPERATION_RECEIPTS_V1").fetchall(),
                                             [("evidence",)] if populated else [])
                            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                                             [("FINANCIAL_OPERATION_RECEIPTS_V1",)])

    def test_legacy_constructors_still_initialize_and_reopen_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            for constructor in (OfflineReservations, OrderLedger):
                store = Path(tmp) / (constructor.__name__ + ".db")
                for _ in range(2):
                    with closing(constructor(store, session_id=fixture.SESSION)):
                        with closing(sqlite3.connect(store)) as db:
                            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))


    def test_v3_capacity_admission_matches_actual_created_buy_and_hold(self):
        from alphora._financial_capacity_reservation import (
            _capacity_history_locked, _capacity_request_digest,
            _append_capacity_reservation_locked,
        )
        for journal in ("DELETE", "WAL"):
            for scenario in ("exact", "wrapper_enrolled", "post_commit_loss", "wrapper_post_commit_loss",
                             "wrapper_post_commit_recovery", "wrapper_wrong_successor", "wrapper_wrong_request",
                             "wrapper_crash_clear", "wrapper_crash_loss", "wrapper_crash_late_loss",
                             "wrapper_concurrent", "wrapper_observation_missing",
                             "wrapper_observation_mismatch", "wrapper_observation_loss",
                             "wrapper_observation_expired_after_stage",
                             "wrapper_observation_prearm_busy",
                             "wrapper_observation_death",
                             "wrapper_observation_expired_after_mutation",
                             "wrapper_observation_expired_after_consume",
                             "wrapper_observation_expired_in_final_fence",
                             "wrapper_repin_after_prearm", "wrapper_repin_after_stage",
                             "wrapper_repin_before_commit", "wrapper_repin_after_commit",
                             "misclassified", "wrong_quantity", "late_loss",
                             "wrong_symbol", "wrong_limit", "wrong_stop", "missing_stop",
                             "checkpoint_loss_before", "checkpoint_loss_late") + (
                                 ("wrapper_observation_commit_busy",) if journal == "DELETE" else ()):
                with self.subTest(journal=journal, scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    store, reference, registry, authority = (root / name for name in
                        ("financial.db", "reference.db", "registry.db", "authority.db"))
                    genesis = dict(GENESIS, capacity_bearing=True)
                    _create_financial_store(store, **genesis)
                    _create_financial_store(reference, **genesis)
                    catalog = _reference_financial_catalog(**genesis)
                    def observe_checkpoint_loss(db):
                        state = SessionEquityCheckpoint(db)._observe_in_transaction(
                            session_id=fixture.SESSION, equity=D("98000"),
                            receipt=fixture.MARK, expected_revision=0,
                            reconciled=True, marks_verified=True)
                        self.assertTrue(state.halted)

                    if scenario == "checkpoint_loss_before":
                        for path in (store, reference):
                            with closing(fixture.connect(path, journal)) as db:
                                db.execute("BEGIN IMMEDIATE")
                                observe_checkpoint_loss(db)
                                db.commit()
                    with closing(fixture.connect(store, journal)) as db:
                        prior = commitment(db, catalog)
                    reservation = dict(revision=0, session=fixture.SESSION, policy="r1",
                                       order=fixture.OID, attempt="attempt", shares=(
                                           99 if scenario == "wrong_quantity" else 100),
                                       other_receipts=1, other_rows=0, other_bytes=0,
                                       max_cell=128, admission_digest="a"*64)
                    request = _capacity_request_digest(
                        **IDENTITY, prior=prior, operation="op", **reservation)
                    args = dict(**IDENTITY, revision=0, prior=prior, operation="op",
                                request_digest=request)
                    pins = ((), () if scenario == "misclassified" else ((1, request),))

                    def apply_admission(tx, db, parts):
                        if scenario != "misclassified":
                            tx.apply("capacity_reservation", _append_capacity_reservation_locked,
                                     db, catalog, trusted_request_digest=request, **reservation)
                        if scenario in ("wrong_symbol", "wrong_limit", "wrong_stop", "missing_stop",
                                        "checkpoint_loss_before", "checkpoint_loss_late"):
                            # Individually checked mutations, intentionally not
                            # the typed pair helper: the owner's final check
                            # must reject an inconsistent but balanced pair.
                            book, ledger, _venue = parts
                            reserved = tx.apply(
                                "book", book._reserve_checked_buy_locked, fixture.OID,
                                PaperAccount(D(100000), D(100000), D(100000),
                                             D(0), fixture.SESSION),
                                BuyProposal("SPY", D(100), D(50), D(48)),
                                fee_budget=D(1), expected_snapshot=tx.check(book._snapshot))
                            created = tx.apply(
                                "ledger", ledger._create_locked, fixture.OID,
                                symbol="QQQ" if scenario == "wrong_symbol" else "SPY",
                                side="BUY", qty=100,
                                limit_price=D(51) if scenario == "wrong_limit" else D(50),
                                stop_price=(None if scenario == "missing_stop" else
                                            D(47) if scenario == "wrong_stop" else D(48)),
                                now=fixture.NOW)
                        else:
                            created, reserved = fixture.admit(tx, parts)
                        self.assertEqual(created.qty, 100)
                        self.assertEqual(reserved.reserved_cash, D(5001))
                        if scenario == "checkpoint_loss_late":
                            tx.apply("session_checkpoint", observe_checkpoint_loss, db)

                    # Stage even the invalid candidate on a separate disposable
                    # store. The verified owner must reject the internally
                    # consistent but wrong quantity, terms or classification.
                    with closing(fixture.connect(reference, journal)) as db:
                        self.assertEqual(commitment(db, catalog), prior)
                        parts = fixture.components(db)
                        reads, tables = _local_settlement_scope(*parts)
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
                                capacity_admission_pins=pins) as tx:
                            tx.apply("operation_receipt", partial(
                                _append_receipt_locked, db, catalog, **args))
                            apply_admission(tx, db, parts)
                            expected = tx.check(_financial_state_commitment_locked, db, catalog)
                    with closing(sqlite3.connect(authority)) as db:
                        db.execute(_REGISTERED_DDL)
                        db.execute("INSERT INTO veto_prepare_v2 VALUES (1, 'portfolio', 'authority', 0, 'CLEAR', NULL)")
                        db.commit()
                    stat = store.stat()
                    with closing(sqlite3.connect(registry)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                        db.execute(_OPERATION_DDL)
                        db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (1, "portfolio", "authority", str(authority), "epoch", None,
                                    str(store), stat.st_dev, stat.st_ino, 0, prior, None, None, 0))
                        db.commit()
                    op = dict(**IDENTITY, store=store, revision=0, prior=prior, operation="op")
                    if scenario == "exact" or scenario.startswith("wrapper_"):
                        # Invoke the actual composed admission boundary, not
                        # only its lower-level transaction primitives.
                        from unittest.mock import patch
                        from alphora._pinned_local_admission import _admit_pinned_first_buy
                        from alphora._financial_operation_registry import _observe_after_pinned_prearm
                        from time import monotonic_ns
                        with closing(fixture.connect(store, journal)) as db:
                            checkpoint_pin = fixture.pin(db)
                        enrollment = (1, "portfolio", "authority", str(authority), "epoch",
                                      None, str(store), stat.st_dev, stat.st_ino,
                                      0, prior, None, None, 0)
                        wrong = next(d * 64 for d in ("a", "b", "c")
                                     if d * 64 not in (prior, expected, request))
                        staged = wrong if scenario == "wrapper_wrong_successor" else expected
                        supplied_request = wrong if scenario == "wrapper_wrong_request" else request
                        call = dict(expected_row=enrollment, expected_catalog=catalog,
                                    operation="op", expected=staged,
                                    trusted_request_digest=supplied_request,
                                    checkpoint_pin=checkpoint_pin, venue_config=fixture.CONFIG,
                                    reservation=reservation,
                                    proposal=BuyProposal("SPY", D(100), D(50), D(48)),
                                    fee_budget=D(1), now=fixture.NOW,
                                    observe=_synthetic_clear_observation,
                                    observation_deadline_ns=monotonic_ns() + 60_000_000_000,
                                    loss_token="observation-loss")
                        if scenario == "wrapper_observation_missing":
                            call.pop("observe")
                            with self.assertRaises(ValueError):
                                _admit_pinned_first_buy(registry, **call)
                        elif scenario in ("wrapper_observation_mismatch", "wrapper_observation_loss"):
                            if scenario == "wrapper_observation_mismatch":
                                call["observe"] = lambda scope: (scope[:3] + ("wrong-session",) + scope[4:], True)
                            else:
                                call["observe"] = lambda scope: (scope, False)
                            with self.assertRaises(ValueError):
                                _admit_pinned_first_buy(registry, **call)
                        elif scenario == "wrapper_observation_prearm_busy":
                            from unittest.mock import Mock
                            call["observe"] = Mock(side_effect=AssertionError(
                                "observer must not run before durable prearm"))
                            with closing(sqlite3.connect(registry, isolation_level=None)) as blocker:
                                blocker.execute("BEGIN IMMEDIATE")
                                try:
                                    with self.assertRaises(sqlite3.OperationalError) as failure:
                                        _admit_pinned_first_buy(registry, **call)
                                    self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                                    call["observe"].assert_not_called()
                                finally:
                                    blocker.execute("ROLLBACK")
                        elif scenario == "wrapper_observation_death":
                            call["observe"] = _die_during_pinned_observation
                            # Fresh process invokes the actual owner with the
                            # original parent-supplied pins.
                            self._spawn_pinned_worker(
                                partial(_admit_pinned_first_buy, **call),
                                (registry,), exitcode=79)
                            call["observe"] = _synthetic_clear_observation
                        elif scenario in ("wrapper_observation_expired_after_mutation",
                                          "wrapper_observation_expired_after_consume"):
                            from alphora import _financial_operation_registry as registry_module
                            from alphora._local_buy_admission import _apply_fresh_local_buy_admission_locked
                            # Execute actual DML and durable consume; change
                            # only the synthetic monotonic clock.
                            def mutate(*a, **kw):
                                result = _apply_fresh_local_buy_admission_locked(*a, **kw)
                                clock.return_value = call["observation_deadline_ns"]
                                return result

                            real_transition = registry_module._transition

                            def consume(*a, **kw):
                                result = real_transition(*a, **kw)
                                if result[13] == 1:
                                    clock.return_value = call["observation_deadline_ns"]
                                return result

                            target, effect = (
                                ("alphora._pinned_local_admission._apply_fresh_local_buy_admission_locked", mutate)
                                if scenario == "wrapper_observation_expired_after_mutation"
                                else ("alphora._financial_operation_registry._transition", consume))
                            with patch("time.monotonic_ns", wraps=monotonic_ns) as clock:
                                with patch(target, side_effect=effect) as intercepted:
                                    with self.assertRaises(ValueError):
                                        _admit_pinned_first_buy(registry, **call)
                                    self.assertTrue(intercepted.called)
                        elif scenario in ("wrapper_observation_expired_in_final_fence",
                                          "wrapper_observation_commit_busy"):
                            from contextlib import contextmanager
                            real_hold = _StagedCommitFence.hold

                            @contextmanager
                            def delay_inside_fence(fence, db):
                                with real_hold(fence, db):
                                    if scenario == "wrapper_observation_expired_in_final_fence":
                                        clock.return_value = call["observation_deadline_ns"]
                                        yield
                                    else:
                                        # A real DELETE-journal reader prevents
                                        # promotion to EXCLUSIVE at COMMIT.
                                        # WAL readers do not impose this lock.
                                        with closing(sqlite3.connect(
                                                store, isolation_level=None, timeout=0)) as reader:
                                            reader.execute("BEGIN")
                                            reader.execute("SELECT COUNT(*) FROM orders").fetchone()
                                            try:
                                                yield
                                            finally:
                                                reader.execute("ROLLBACK")

                            with patch("time.monotonic_ns", wraps=monotonic_ns) as clock:
                                with patch.object(_StagedCommitFence, "hold", delay_inside_fence):
                                    if scenario == "wrapper_observation_commit_busy":
                                        with self.assertRaises(sqlite3.OperationalError) as failure:
                                            _admit_pinned_first_buy(registry, **call)
                                        self.assertEqual(failure.exception.sqlite_errorcode,
                                                         sqlite3.SQLITE_BUSY)
                                    else:
                                        with self.assertRaises(ValueError):
                                            _admit_pinned_first_buy(registry, **call)
                        elif scenario == "wrapper_observation_expired_after_stage":
                            def expire_after_stage(*a, **kw):
                                result = _stage_expected(*a, **kw)
                                clock.return_value = call["observation_deadline_ns"]
                                return result
                            with patch("time.monotonic_ns", wraps=monotonic_ns) as clock:
                                with patch("alphora._pinned_local_admission._stage_expected",
                                           side_effect=expire_after_stage):
                                    with self.assertRaises(ValueError):
                                        _admit_pinned_first_buy(registry, **call)
                        elif scenario.startswith("wrapper_crash_"):
                            # The parent retains the original independent synthetic pins.
                            # A genuinely fresh process exits at the actual post-COMMIT cut.
                            self._spawn_pinned_worker(_die_after_pinned_financial_commit,
                                                      (registry, call), exitcode=79)
                        elif scenario in ("wrapper_post_commit_loss", "wrapper_post_commit_recovery"):
                            # Inject uncertainty precisely after the real
                            # financial COMMIT but before registry finalization.
                            with patch("alphora._pinned_local_admission._finalize_committed_operation",
                                       side_effect=RuntimeError("injected finalization interruption")):
                                with self.assertRaisesRegex(RuntimeError, "injected finalization interruption"):
                                    _admit_pinned_first_buy(registry, **call)
                        elif scenario.startswith("wrapper_repin_"):
                            # The original external enrollment is unchanged.
                            # Simulate a valid-looking alternate authority path
                            # between real protocol boundaries. No mock replaces
                            # the underlying financial or registry transactions.
                            alternate = root / "alternate_authority.db"
                            with closing(sqlite3.connect(alternate)) as db:
                                db.execute("CREATE TABLE evidence (value TEXT)")
                                db.commit()
                            from alphora._local_buy_admission import (
                                _apply_fresh_local_buy_admission_locked,
                            )
                            target, real, before = {
                                "wrapper_repin_after_prearm": (
                                    "_observe_after_pinned_prearm", _observe_after_pinned_prearm, False),
                                "wrapper_repin_after_stage": (
                                    "_stage_expected", _stage_expected, False),
                                "wrapper_repin_before_commit": (
                                    "_apply_fresh_local_buy_admission_locked",
                                    _apply_fresh_local_buy_admission_locked, False),
                                "wrapper_repin_after_commit": (
                                    "_finalize_committed_operation",
                                    _finalize_committed_operation, True),
                            }[scenario]

                            def repin():
                                with closing(sqlite3.connect(registry)) as db:
                                    db.execute("UPDATE veto_registry_v3 SET authority_path=?",
                                               (str(alternate),))
                                    db.commit()

                            def interleave(*a, **kw):
                                if before:
                                    repin()
                                result = real(*a, **kw)
                                if not before:
                                    repin()
                                return result

                            with patch("alphora._pinned_local_admission." + target,
                                       side_effect=interleave) as intercepted:
                                with self.assertRaisesRegex(
                                        ValueError, "FINANCIAL_OPERATION_REGISTRY_UNVERIFIED"):
                                    _admit_pinned_first_buy(registry, **call)
                                intercepted.assert_called_once()
                        elif scenario == "wrapper_concurrent":
                            # Race identical immutable pins through the actual
                            # registry and financial writer on separate threads.
                            # No mocked persistence or retry: one winner only.
                            from concurrent.futures import ThreadPoolExecutor
                            from threading import Barrier
                            start = Barrier(2)

                            def concurrent_attempt():
                                start.wait(timeout=10)
                                try:
                                    return _admit_pinned_first_buy(registry, **call)
                                except ValueError as exc:
                                    return exc

                            with ThreadPoolExecutor(max_workers=2) as pool:
                                futures = [pool.submit(concurrent_attempt) for _ in range(2)]
                                results = [future.result(timeout=30) for future in futures]
                            rejected = [item for item in results if isinstance(item, ValueError)]
                            committed = [item for item in results if not isinstance(item, ValueError)]
                            self.assertEqual(len(rejected), 1, results)
                            self.assertRegex(str(rejected[0]), "FINANCIAL_OPERATION_REGISTRY_UNVERIFIED")
                            self.assertEqual(len(committed), 1, results)
                            created, reserved, final = committed[0]
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(reserved.reserved_cash, D(5001))
                            self.assertEqual(final[9:], (1, expected, None, None, 0))
                        elif scenario == "wrapper_enrolled":
                            from hashlib import sha256
                            import json
                            from alphora._enrolled_synthetic_fixture import _run_enrolled_first_fixture

                            def file_pin(path):
                                info = path.stat()
                                return [str(path), info.st_dev, info.st_ino]

                            manifest = dict(fixture="offline-genesis-first-buy-v1",
                                            registry=file_pin(registry),
                                            authority=file_pin(authority),
                                            row=list(enrollment), successor=expected)

                            def wire(doc):
                                return json.dumps(doc, sort_keys=True,
                                                  separators=(",", ":")).encode("ascii")

                            raw = wire(manifest)
                            trusted = sha256(raw).hexdigest()
                            for bad, digest in (
                                    (raw, None),
                                    (raw + b" ", trusted),
                                    (wire(manifest | {"fixture": "unknown"}), trusted)):
                                with self.assertRaises(ValueError):
                                    _run_enrolled_first_fixture(bad, trusted_digest=digest)
                            wrong_registry = manifest | {
                                "registry": [str(registry), registry.stat().st_dev, 0]}
                            bad = wire(wrong_registry)
                            with self.assertRaises(ValueError):
                                _run_enrolled_first_fixture(bad, trusted_digest=sha256(bad).hexdigest())
                            with closing(sqlite3.connect(registry)) as db:
                                self.assertEqual(db.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone(), enrollment)
                            with closing(fixture.connect(store, journal)) as db:
                                self.assertEqual(commitment(db, catalog), prior)
                            from alphora._enrolled_synthetic_launcher import launch_enrolled_first_fixture
                            from unittest.mock import patch as launcher_patch
                            # Explicitly separate owner-provisioned roots for
                            # distinct test scenarios, not runtime re-enrollment.
                            with tempfile.TemporaryDirectory() as external:
                                trust = Path(external).resolve()
                                (trust / "manifest.sha256").write_text(trusted + "\n", encoding="ascii")
                                self._spawn_pinned_worker(
                                    _die_after_external_retirement, (raw, trust), exitcode=79)
                                self.assertEqual((trust / "retired").read_text(encoding="ascii"),
                                                 trusted + "\n")
                                with launcher_patch(
                                        "alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture"
                                ) as forbidden:
                                    with self.assertRaises(ValueError):
                                        launch_enrolled_first_fixture(raw, trust_root=trust)
                                    forbidden.assert_not_called()
                                with closing(fixture.connect(store, journal)) as db:
                                    self.assertEqual(commitment(db, catalog), prior)
                            # Inject file/directory sync faults against real
                            # independently provisioned roots and actual financial
                            # stores. No observer or financial mutation may occur.
                            import stat as file_stat
                            real_fsync = os.fsync
                            for fail_directory in (False, True):
                                with tempfile.TemporaryDirectory() as external:
                                    trust = Path(external).resolve()
                                    (trust / "manifest.sha256").write_text(
                                        trusted + "\n", encoding="ascii")

                                    def fail_sync(fd):
                                        is_directory = file_stat.S_ISDIR(os.fstat(fd).st_mode)
                                        if is_directory == fail_directory:
                                            raise OSError("injected retirement fsync failure")
                                        return real_fsync(fd)

                                    with launcher_patch(
                                            "alphora._enrolled_synthetic_launcher.os.fsync",
                                            side_effect=fail_sync), launcher_patch(
                                            "alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture"
                                    ) as forbidden:
                                        with self.assertRaisesRegex(ValueError, "ENROLLED_SYNTHETIC_FIXTURE_UNVERIFIED"):
                                            launch_enrolled_first_fixture(raw, trust_root=trust)
                                        forbidden.assert_not_called()
                                    self.assertTrue((trust / "retired").exists())
                                    with launcher_patch(
                                            "alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture"
                                    ) as forbidden:
                                        with self.assertRaises(ValueError):
                                            launch_enrolled_first_fixture(raw, trust_root=trust)
                                        forbidden.assert_not_called()
                                    with closing(sqlite3.connect(registry)) as db:
                                        self.assertEqual(db.execute(
                                            "SELECT * FROM veto_registry_v3").fetchone(), enrollment)
                                    with closing(sqlite3.connect(authority)) as db:
                                        self.assertEqual(db.execute(
                                            "SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                            (0, "CLEAR", None))
                                    with closing(fixture.connect(store, journal)) as db:
                                        self.assertEqual(commitment(db, catalog), prior)
                            with tempfile.TemporaryDirectory() as external:
                                trust = Path(external).resolve()
                                with self.assertRaises(ValueError):
                                    launch_enrolled_first_fixture(raw, trust_root=trust)
                                (trust / "manifest.sha256").write_text(trusted + "\n", encoding="ascii")
                                with self.assertRaises(ValueError):
                                    launch_enrolled_first_fixture(raw + b" ", trust_root=trust)
                                self.assertFalse((trust / "retired").exists())
                                # Compete for one independently retained root
                                # through the actual enrolled financial owner.
                                from concurrent.futures import ThreadPoolExecutor
                                from threading import Barrier
                                start = Barrier(2)

                                def competing_launch():
                                    start.wait(timeout=10)
                                    try:
                                        return launch_enrolled_first_fixture(raw, trust_root=trust)
                                    except ValueError as exc:
                                        return exc

                                # Both launcher and fixture use the same error
                                # token. A real wrapping spy distinguishes early
                                # retirement denial from a late fixture rejection.
                                from threading import Lock
                                entries = []
                                entry_lock = Lock()

                                def observe_entry(*args, **kwargs):
                                    with entry_lock:
                                        entries.append((args, kwargs))
                                    return _run_enrolled_first_fixture(*args, **kwargs)

                                with launcher_patch(
                                        "alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture",
                                        side_effect=observe_entry):
                                    with ThreadPoolExecutor(max_workers=2) as pool:
                                        futures = [pool.submit(competing_launch) for _ in range(2)]
                                        results = [future.result(timeout=30) for future in futures]
                                self.assertEqual(entries, [((raw,), {"trusted_digest": trusted})])
                                failures = [x for x in results if isinstance(x, ValueError)]
                                winners = [x for x in results if not isinstance(x, ValueError)]
                                self.assertEqual(len(failures), 1, results)
                                self.assertRegex(str(failures[0]), "ENROLLED_SYNTHETIC_FIXTURE_UNVERIFIED")
                                self.assertEqual(len(winners), 1, results)
                                created, reserved, final = winners[0]
                                self.assertEqual((trust / "retired").read_text(encoding="ascii"),
                                                 trusted + "\n")
                                with launcher_patch(
                                        "alphora._enrolled_synthetic_launcher._run_enrolled_first_fixture"
                                ) as forbidden:
                                    with self.assertRaises(ValueError):
                                        launch_enrolled_first_fixture(raw, trust_root=trust)
                                    forbidden.assert_not_called()
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(reserved.reserved_cash, D(5001))
                            self.assertEqual(final[9:], (1, expected, None, None, 0))
                            with self.assertRaises(ValueError):
                                _run_enrolled_first_fixture(raw, trusted_digest=trusted)
                        elif scenario == "exact":
                            created, reserved, final = _admit_pinned_first_buy(registry, **call)
                            self.assertEqual(created.status, "CREATED")
                            self.assertEqual(reserved.reserved_cash, D(5001))
                            self.assertEqual(final[9:], (1, expected, None, None, 0))
                        else:
                            with self.assertRaises(ValueError):
                                _admit_pinned_first_buy(registry, **call)
                        with closing(sqlite3.connect(registry)) as db:
                            observed = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                        if scenario in ("exact", "wrapper_concurrent", "wrapper_enrolled"):
                            self.assertEqual(observed, enrollment[:9] + (1, expected, None, None, 0))
                        elif scenario in ("wrapper_wrong_request", "wrapper_observation_missing",
                                          "wrapper_observation_prearm_busy"):
                            self.assertEqual(observed, enrollment)
                        elif scenario in ("wrapper_observation_mismatch", "wrapper_observation_death"):
                            self.assertEqual(observed, enrollment[:11] + ("op", None, 0))
                        elif scenario == "wrapper_observation_loss":
                            self.assertEqual(observed, enrollment[:5] + ("observation-loss",) +
                                             enrollment[6:11] + ("op", None, 0))
                        elif scenario in ("wrapper_observation_expired_after_stage",
                                          "wrapper_observation_expired_after_mutation",
                                          "wrapper_observation_expired_after_consume",
                                          "wrapper_observation_expired_in_final_fence",
                                          "wrapper_observation_commit_busy"):
                            self.assertEqual(observed, enrollment[:11] + ("op", expected,
                                             int(scenario in ("wrapper_observation_expired_after_consume",
                                                              "wrapper_observation_expired_in_final_fence",
                                                              "wrapper_observation_commit_busy"))))
                        elif scenario == "wrapper_wrong_successor":
                            self.assertEqual(observed, enrollment[:11] + ("op", staged, 0))
                        elif (scenario in ("wrapper_post_commit_loss", "wrapper_post_commit_recovery")
                              or scenario.startswith("wrapper_crash_")):
                            self.assertEqual(observed, enrollment[:11] + ("op", expected, 1))
                        elif scenario.startswith("wrapper_repin_"):
                            changed = enrollment[:3] + (str(alternate),) + enrollment[4:11]
                            self.assertEqual(observed, changed + (
                                "op",
                                None if scenario == "wrapper_repin_after_prearm" else expected,
                                int(scenario == "wrapper_repin_after_commit")))
                        # A rejected request before prearm can be corrected;
                        # all prearmed or completed attempts must reject replay.
                        if scenario in ("wrapper_observation_death",
                                        "wrapper_observation_expired_after_mutation",
                                        "wrapper_observation_expired_after_consume",
                                        "wrapper_observation_expired_in_final_fence",
                                        "wrapper_observation_commit_busy"):
                            # Cold reopen denies a distinct old-CLEAR intent.
                            with self.assertRaises(ValueError):
                                _prearm_pinned_operation(
                                    registry, expected_row=enrollment,
                                    expected_catalog=catalog, operation="distinct-buy")
                            with closing(sqlite3.connect(registry)) as db:
                                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                                 observed)
                        if scenario not in ("wrapper_wrong_request", "wrapper_observation_prearm_busy"):
                            with self.assertRaises(ValueError):
                                _admit_pinned_first_buy(registry, **call)
                            with closing(sqlite3.connect(registry)) as db:
                                self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                                 observed)
                    else:
                        _prearm_operation(registry, **op)
                        _stage_expected(registry, **op, expected=expected)
                        with closing(fixture.connect(store, journal)) as db:
                            pin = fixture.pin(db)
                            parts = fixture.components(db)
                            reads, tables = _local_settlement_scope(*parts)
                            fence = _StagedCommitFence(
                                registry, **op, expected=expected, expected_catalog=catalog,
                                trusted_request_digest=request)

                            def attempt():
                                with _verified_settled_financial_write(
                                        db, reads, tables, session_id=fixture.SESSION,
                                        venue_config=fixture.CONFIG, settled_policy_revision="r1",
                                        checkpoint_pin=pin, commit_fence=fence,
                                        capacity_admission_pins=pins) as tx:
                                    apply_admission(tx, db, parts)
                                    if scenario == "late_loss":
                                        _publish_loss(registry, **IDENTITY, token="loss")

                            if scenario in ("exact", "post_commit_loss"):
                                attempt()
                            elif scenario == "late_loss":
                                with self.assertRaises(ValueError):
                                    attempt()
                            elif scenario in ("checkpoint_loss_before", "checkpoint_loss_late"):
                                with self.assertRaisesRegex(
                                        FinancialTransactionError, "FRESH_LOCAL_BUY_ADMISSION_MISMATCH"):
                                    attempt()
                            else:
                                with self.assertRaisesRegex(ValueError,
                                                            "FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED"):
                                    attempt()
                            self.assertFalse(db.in_transaction)
                    with closing(fixture.connect(store, journal)) as db:
                        accepted = scenario in ("exact", "wrapper_enrolled", "post_commit_loss", "wrapper_post_commit_loss",
                                                "wrapper_concurrent", "wrapper_repin_after_commit",
                                                "wrapper_post_commit_recovery") or scenario.startswith("wrapper_crash_")
                        self.assertEqual(commitment(db, catalog), expected if accepted else prior)
                        for table in ("orders", "buy_intents", "financial_operation_receipts_v1",
                                      "financial_capacity_reservations_v1"):
                            self.assertEqual(db.execute("SELECT COUNT(*) FROM main." + table).fetchone(),
                                             (int(accepted),))
                        if scenario.startswith("checkpoint_loss_"):
                            # A pre-existing LOSS survives rejection; the
                            # provisional late mark rolls back with the BUY.
                            # Independent LOSS publication is still required.
                            self.assertEqual(fixture.pin(db)[0].halted,
                                             scenario == "checkpoint_loss_before")
                        if accepted:
                            self.assertEqual(db.execute("SELECT shares FROM main.financial_capacity_reservations_v1").fetchall(),
                                             [(100,)])
                    if scenario in ("exact", "wrapper_concurrent", "wrapper_enrolled"):
                        final = _finalize_committed_operation(
                            registry, store=store, expected_catalog=catalog,
                            expected=expected, **args)
                        self.assertEqual(final[9:], (1, expected, None, None, 0))
                    elif (scenario in ("post_commit_loss", "wrapper_post_commit_loss",
                                       "wrapper_post_commit_recovery")
                          or scenario.startswith("wrapper_crash_")):
                        # The actual simulated CREATED order, hold, receipt and
                        # capacity reservation have committed; registry is still
                        # consumed/PENDING. An independently published LOSS must
                        # not erase those obligations or authorize another BUY.
                        with closing(sqlite3.connect(registry)) as db:
                            pending = db.execute("SELECT * FROM veto_registry_v3").fetchone()
                        self.assertIsNone(pending[5])
                        self.assertEqual(pending[9:], (0, prior, "op", expected, 1))
                        loss_witness = ("loss" if scenario in ("post_commit_loss", "wrapper_post_commit_loss",
                                                               "wrapper_crash_loss") else None)
                        if loss_witness:
                            _publish_loss(registry, **IDENTITY, token=loss_witness)
                        # The wrapper receives original external pins on cold
                        # recovery, never a new identity from the candidate.
                        if scenario.startswith("wrapper_"):
                            from alphora._pinned_local_admission import _recover_pinned_first_buy
                            recovery = dict(expected_row=enrollment, expected_catalog=catalog,
                                            operation="op", expected=expected,
                                            trusted_request_digest=request,
                                            required_loss=loss_witness)
                            with closing(sqlite3.connect(registry)) as db:
                                before_recovery = db.execute(
                                    "SELECT * FROM veto_registry_v3").fetchone()
                            for invalid in (
                                    dict(expected_row=enrollment[:3] + (str(root / "other.db"),)
                                         + enrollment[4:]),
                                    dict(expected=wrong),
                                    dict(trusted_request_digest=wrong),
                                    dict(expected_row=enrollment[:9] + (1,) + enrollment[10:]),
                                    dict(required_loss="wrong-loss")):
                                with self.assertRaises(ValueError):
                                    _recover_pinned_first_buy(registry, **(recovery | invalid))
                                with closing(sqlite3.connect(registry)) as db:
                                    self.assertEqual(db.execute(
                                        "SELECT * FROM veto_registry_v3").fetchone(), before_recovery)
                            if scenario == "wrapper_crash_late_loss":
                                # Publish a cooperating LOSS after finalization
                                # commits but before its fresh readback.
                                from alphora import _financial_operation_finalization as finalizer
                                real_open = finalizer._open
                                openings = []

                                def publish_before_readback(path):
                                    openings.append(path)
                                    if len(openings) == 3:
                                        _publish_loss(registry, **IDENTITY, token="loss")
                                    return real_open(path)

                                with patch.object(finalizer, "_open", side_effect=publish_before_readback):
                                    final = _recover_pinned_first_buy(registry, **recovery)
                                self.assertEqual(len(openings), 3)
                                loss_witness = "loss"
                            elif scenario.startswith("wrapper_crash_"):
                                expected_final = (enrollment[:5] + (loss_witness,) +
                                                  enrollment[6:9] + (1, expected, None, None, 0))
                                self._spawn_pinned_worker(_cold_pinned_recovery,
                                                          (registry, recovery, expected_final),
                                                          exitcode=0)
                                final = _recover_pinned_first_buy(registry, **recovery)
                            else:
                                final = _recover_pinned_first_buy(registry, **recovery)
                            self.assertEqual(_recover_pinned_first_buy(registry, **recovery), final)
                            with self.assertRaises(ValueError):
                                _admit_pinned_first_buy(registry, **call)
                        else:
                            final_args = dict(store=store, expected_catalog=catalog,
                                              expected=expected, required_loss=loss_witness, **args)
                            final = _finalize_committed_operation(registry, **final_args)
                            self.assertEqual(_finalize_committed_operation(registry, **final_args), final)
                        self.assertEqual(final[5], loss_witness)
                        self.assertEqual(final[9:], (1, expected, None, None, 0))
                        if loss_witness:
                            with self.assertRaises(ValueError):
                                _prearm_operation(registry, **IDENTITY, store=store,
                                                  revision=1, prior=expected, operation="next")
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute("SELECT * FROM veto_registry_v3").fetchone(),
                                             final)
                        with closing(fixture.connect(store, journal)) as db:
                            self.assertEqual(commitment(db, catalog), expected)
                            book, ledger, _venue = fixture.components(db)
                            self.assertEqual(book.snapshot().reserved_cash, D(5001))
                            self.assertEqual(ledger.get(fixture.OID).status, "CREATED")
                            for table in ("orders", "buy_intents", "financial_operation_receipts_v1",
                                          "financial_capacity_reservations_v1"):
                                self.assertEqual(db.execute("SELECT COUNT(*) FROM main." + table).fetchone(),
                                                 (1,))
                            self.assertEqual(db.execute("SELECT shares FROM main.financial_capacity_reservations_v1").fetchall(),
                                             [(100,)])
                    elif scenario == "late_loss":
                        with closing(sqlite3.connect(registry)) as db:
                            self.assertEqual(db.execute("SELECT veto FROM veto_registry_v3").fetchone(), ("loss",))
