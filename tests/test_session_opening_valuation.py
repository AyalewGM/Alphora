"""Synthetic opening valuation contract tests, not operational rollover."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
import hashlib
import json
import unittest
from zoneinfo import ZoneInfo

from alphora._exact_valuation import scaled, policy_scaled, loss_required
from alphora._session_opening_valuation import OpeningMark, inspect_opening_valuation
from alphora.paper_config import PaperRiskConfig
from alphora.research.session_calendar import VenueDay, inspect_session_calendar
from alphora.session_equity import SessionEquityState

ET = ZoneInfo("America/New_York")
A, B, C, M = (c * 64 for c in "abcd")


class OpeningValuationTests(unittest.TestCase):
    def setUp(self):
        self.close = datetime(2026, 11, 27, 13, tzinfo=ET)
        self.open = datetime(2026, 11, 30, 9, 30, tzinfo=ET)
        available = datetime(2026, 11, 26, 12, tzinfo=ET)
        days = (
            VenueDay(date(2026, 11, 27), "EARLY_CLOSE",
                     self.close.replace(hour=9, minute=30), self.close, available),
            VenueDay(date(2026, 11, 28), "CLOSED", None, None, available, "WEEKEND"),
            VenueDay(date(2026, 11, 29), "CLOSED", None, None, available, "WEEKEND"),
            VenueDay(date(2026, 11, 30), "REGULAR", self.open,
                     self.open.replace(hour=16, minute=0), available),
        )
        self.calendar = inspect_session_calendar(
            days, venue_mic="XNYS", start=days[0].day, end=days[-1].day,
            source="synthetic", revision="1", license_claim="synthetic",
            as_of=available)
        policy = PaperRiskConfig()
        self.prior = SessionEquityState(
            "2026-11-27", D("100000"), D("100000"), A, B, 1, 1,
            False, policy, policy.receipt())

    def pin(self, price, equity, *, cash="90000", positions=None,
            predecessor=C, received=None, cutoff=None):
        received = received or self.open
        cutoff = cutoff or self.open
        if positions is None:
            positions = [["ABC", 100, price, M,
                          received.astimezone(timezone.utc).isoformat()]]
        # Independent fixture serialization; do not obtain the expected pin
        # from the function under test.
        payload = {
            "domain": "alphora-paper-opening-valuation-v2",
            "previous_session": "2026-11-27", "next_session": "2026-11-30",
            "previous_revision": 1, "previous_opening_receipt": A,
            "previous_mark_receipt": B, "previous_opening_equity": "100000",
            "previous_close_equity": "100000",
            "policy_receipt": self.prior.policy_receipt,
            "predecessor_financial_receipt": predecessor,
            "calendar_receipt": self.calendar.sha256, "venue": "XNYS",
            "previous_close_at": self.close.astimezone(timezone.utc).isoformat(),
            "opening_at": self.open.astimezone(timezone.utc).isoformat(),
            "final_mark_received_at": self.close.astimezone(timezone.utc).isoformat(),
            "decision_cutoff": cutoff.astimezone(timezone.utc).isoformat(),
            "cash": cash, "positions": positions,
            "opening_equity": equity,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
            separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()

    def check(self, price="150", equity="105000", **changes):
        args = dict(prior=self.prior, next_session="2026-11-30",
                    calendar=self.calendar, expected_calendar_sha256=self.calendar.sha256,
                    expected_venue_mic="XNYS", final_mark_at=self.close,
                    opening_at=self.open, final_mark_received_at=self.close,
                    decision_cutoff=self.open, cash=D("90000"), positions=(("ABC", 100),),
                    marks=(OpeningMark("ABC", D(price), self.open, M, self.open),),
                    predecessor_financial_receipt=C, expected_revision=1,
                    expected_evidence_receipt=self.pin(price, equity))
        args.update(changes)
        return inspect_opening_valuation(**args)

    def test_overnight_change_and_exact_intraday_loss_boundaries(self):
        for price, opening, gap, cases in (
            ("150", "105000", "5000", (("102000", True), ("102900", True),
                                        ("102900.01", False), ("102899.99", True))),
            ("50", "95000", "-5000", (("93100", True), ("93100.01", False),
                                      ("93099.99", True))),
        ):
            with self.subTest(opening=opening), localcontext() as ctx:
                ctx.prec = 3
                result = self.check(price, opening)
                self.assertEqual(result.opening_equity, D(opening))
                self.assertEqual(result.overnight_change, D(gap))
                for current, halted in cases:
                    self.assertEqual(loss_required(scaled(result.opening_equity),
                        scaled(D(current)), policy_scaled(D(".02"))), halted)

    def test_missing_duplicate_stale_or_extra_marks_rejected(self):
        valid = OpeningMark("ABC", D("150"), self.open, M, self.open)
        for changes in (
            {"marks": ()},
            {"positions": (("ABC", 100), ("ABC", 100)), "marks": (valid, valid)},
            {"marks": (replace(valid, observed_at=self.open - timedelta(seconds=1)),)},
            {"marks": (replace(valid, observed_at=self.open + timedelta(seconds=1)),)},
            {"marks": (replace(valid, symbol="XYZ"),)},
            {"marks": (replace(valid, source_receipt="bad"),)},
            {"positions": (("ABC", True),)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_pin_binds_financial_lineage_calendar_policy_and_values(self):
        for changes in (
            {"cash": D("90001")},
            {"expected_revision": 2},
            {"expected_evidence_receipt": "0" * 64},
            {"predecessor_financial_receipt": "0" * 64},
            {"expected_calendar_sha256": "0" * 64},
            {"expected_venue_mic": "XNAS"},
            {"next_session": "2026-11-29"},
            {"prior": replace(self.prior, policy_receipt="0" * 64)},
            {"prior": replace(self.prior, last_mark_receipt="0" * 64)},
            {"opening_at": self.open - timedelta(seconds=1)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_prior_safety_veto_and_noncent_opening_fail_closed(self):
        for prior in (
            replace(self.prior, halted=True),
            replace(self.prior, permanent_veto_reason="FATAL"),
            replace(self.prior, last_equity=D("98000")),
        ):
            with self.subTest(prior=prior), self.assertRaises(ValueError):
                self.check(prior=prior)
        with self.assertRaises(ValueError):
            self.check(marks=(OpeningMark("ABC", D("150.00001"), self.open, M, self.open),))

    def test_exact_repeat_is_read_only_and_same_result(self):
        self.assertEqual(self.check(), self.check())
        self.assertEqual(self.prior.revision, 1)
        self.assertFalse(self.prior.halted)


    def test_availability_cutoff_and_corrected_receipt(self):
        delayed = self.open + timedelta(seconds=1)
        mark = OpeningMark("ABC", D("150"), self.open, M, delayed)
        with self.assertRaisesRegex(ValueError, "OPENING_MARK_UNAVAILABLE_AT_DECISION"):
            self.check(marks=(mark,))
        result = self.check(marks=(mark,), decision_cutoff=delayed,
                            expected_evidence_receipt=self.pin(
                                "150", "105000", received=delayed, cutoff=delayed))
        self.assertEqual(result.opening_equity, D("105000"))
        for changes in (
            {"marks": (replace(mark, received_at=self.open - timedelta(seconds=1)),)},
            {"marks": (replace(mark, received_at=self.open, source_receipt="e" * 64),)},
            {"decision_cutoff": self.open - timedelta(seconds=1)},
            {"decision_cutoff": self.open.replace(hour=16, minute=0)},
            {"final_mark_received_at": delayed},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_common_owner_reads_locked_book_and_rejects_changed_pin(self):
        from contextlib import closing
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import sqlite3
        from alphora._financial_genesis import _create_financial_store
        from alphora._financial_preflight import (
            _financial_state_commitment_locked, _reference_financial_catalog)
        from alphora._financial_transaction import _financial_write, FinancialTransactionError
        from alphora._session_opening_valuation import (
            _inspect_common_owner_opening_locked, _inspect_pinned_rollover_request_locked)
        from alphora.session_equity import SessionEquityCheckpoint
        import test_checkpoint_admission_pin_regressions as fixture

        genesis = dict(session_id=self.prior.session_id, venue_config=fixture.CONFIG,
                       checkpoint_opening_receipt=A)
        catalog = _reference_financial_catalog(**genesis)
        origin = hashlib.sha256(json.dumps({
            "domain": "alphora-order-origin-history-v1",
            "session_id": self.prior.session_id, "event_count": 0, "tip": "0" * 64,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), TemporaryDirectory() as root:
                path = Path(root) / "financial.db"
                _create_financial_store(path, **genesis)
                with closing(fixture.connect(path, journal)) as db:
                    checkpoint = SessionEquityCheckpoint(db)
                    db.execute("BEGIN IMMEDIATE")
                    checkpoint._observe_in_transaction(
                        session_id=self.prior.session_id, equity=D("100000"),
                        receipt=B, expected_revision=0,
                        reconciled=True, marks_verified=True)
                    commitment = _financial_state_commitment_locked(db, catalog)
                    db.execute("COMMIT")
                    before = tuple(db.iterdump())
                    snapshots = {"financial": lambda: tuple(db.iterdump())}
                    args = dict(expected_catalog=catalog,
                        previous_session=self.prior.session_id, venue_config=fixture.CONFIG,
                        settled_policy_revision="r1",
                        predecessor_financial_receipt=commitment,
                        origin_history_pin=(0, origin),
                        next_session="2026-11-30", calendar=self.calendar,
                        expected_calendar_sha256=self.calendar.sha256,
                        expected_venue_mic="XNYS", final_mark_at=self.close,
                        final_mark_received_at=self.close, opening_at=self.open,
                        decision_cutoff=self.open, marks=(), expected_revision=1,
                        expected_evidence_receipt=self.pin(
                            "", "100000", cash="100000", positions=[],
                            predecessor=commitment))
                    with _financial_write(db, snapshots) as owner:
                        result = _inspect_common_owner_opening_locked(db, owner=owner, **args)
                        self.assertEqual(result.opening_equity, D("100000"))
                        self.assertEqual(_inspect_common_owner_opening_locked(
                            db, owner=owner, **args), result)
                        with closing(sqlite3.connect(path, timeout=0,
                                                     isolation_level=None)) as competitor:
                            with self.assertRaises(sqlite3.OperationalError):
                                competitor.execute("BEGIN IMMEDIATE")
                    self.assertEqual(tuple(db.iterdump()), before)
                    # Fault-inject an internally valid but incompatible
                    # checkpoint snapshot. The common book still uses the
                    # default policy and initial opening baseline. The
                    # read-only owner must reject before issuing a plan,
                    # including when the exception is caught by its caller.
                    from unittest.mock import patch
                    prior = checkpoint.snapshot()
                    tighter = replace(prior.policy, daily_loss_fraction=D("0.01"))
                    for inconsistent in (
                        replace(prior, policy=tighter, policy_receipt=tighter.receipt()),
                        replace(prior, opening_equity=D("95000")),
                    ):
                        with self.subTest(inconsistent=inconsistent), self.assertRaisesRegex(
                                FinancialTransactionError, "FINANCIAL_TRANSACTION_UNUSABLE"):
                            with _financial_write(db, snapshots) as owner:
                                with patch.object(SessionEquityCheckpoint,
                                                  "_snapshot_in_transaction",
                                                  return_value=inconsistent):
                                    with self.assertRaisesRegex(ValueError,
                                            "OPENING_BOOK_CHECKPOINT_POLICY_OR_BASELINE_MISMATCH"):
                                        _inspect_common_owner_opening_locked(db, owner=owner, **args)
                        self.assertEqual(tuple(db.iterdump()), before)
                    # Independently serialize the prospective protected CAS
                    # request. A hypothetical successor pin here is not proof
                    # of any real successor or authenticated registry.
                    request_payload = {
                        "domain": "alphora-paper-rollover-request-v1",
                        "registry_identity": ["portfolio", "authority", "epoch"],
                        "registry_revision": 7,
                        "previous_session": self.prior.session_id,
                        "next_session": "2026-11-30",
                        "checkpoint_revision": 1,
                        "predecessor_financial_receipt": commitment,
                        "successor_financial_receipt": "e" * 64,
                        "opening_evidence_receipt": args["expected_evidence_receipt"],
                        "origin_history_pin": [0, origin],
                        "settled_policy_revision": "r1",
                    }
                    request = dict(args, registry_identity=("portfolio", "authority", "epoch"),
                        registry_revision=7, successor_financial_receipt="e" * 64,
                        expected_request_digest=hashlib.sha256(json.dumps(
                            request_payload, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=True).encode("ascii")).hexdigest())
                    with _financial_write(db, snapshots) as owner:
                        plan = _inspect_pinned_rollover_request_locked(db, owner=owner, **request)
                        self.assertEqual(plan.valuation.opening_equity, D("100000"))
                        self.assertEqual(plan.registry_revision, 7)
                        self.assertEqual(plan.request_digest, request["expected_request_digest"])
                        self.assertEqual(plan.origin_history_pin, (0, origin))
                        self.assertEqual(_inspect_pinned_rollover_request_locked(
                            db, owner=owner, **request), plan)
                    for substitutions in (
                        dict(registry_revision=8),
                        dict(registry_identity=("portfolio", "authority", "other")),
                        dict(successor_financial_receipt="f" * 64),
                        dict(expected_request_digest="f" * 64),
                    ):
                        with self.subTest(substitutions=substitutions), self.assertRaisesRegex(
                                FinancialTransactionError, "FINANCIAL_TRANSACTION_UNUSABLE"):
                            with _financial_write(db, snapshots) as owner:
                                # Catch the rejection INSIDE the transaction;
                                # owner must still prevent its final commit.
                                with self.assertRaisesRegex(ValueError, "ROLLOVER_REQUEST_PIN_MISMATCH"):
                                    _inspect_pinned_rollover_request_locked(
                                        db, owner=owner, **dict(request, **substitutions))
                        self.assertEqual(tuple(db.iterdump()), before)
                    # A preceding provisional write must roll back too, even
                    # when the caller catches the opening verification error.
                    with self.assertRaisesRegex(FinancialTransactionError,
                                                "FINANCIAL_TRANSACTION_UNUSABLE"):
                        with _financial_write(db, snapshots) as owner:
                            owner.apply("financial", checkpoint._observe_in_transaction,
                                session_id=self.prior.session_id, equity=D("100001"),
                                receipt="e" * 64, expected_revision=1,
                                reconciled=True, marks_verified=True)
                            with self.assertRaisesRegex(ValueError,
                                    "OPENING_FINANCIAL_PREDECESSOR_MISMATCH"):
                                _inspect_pinned_rollover_request_locked(
                                    db, owner=owner, **request)
                    self.assertEqual(tuple(db.iterdump()), before)
                    # A bare deferred transaction is not a common owner.
                    db.execute("BEGIN")
                    db.execute("SELECT * FROM main.book_meta").fetchall()
                    try:
                        with self.assertRaisesRegex(ValueError, "OPENING_COMMON_OWNER_REQUIRED"):
                            _inspect_common_owner_opening_locked(db, owner=None, **args)
                        with self.assertRaisesRegex(FinancialTransactionError,
                                                    "NESTED_FINANCIAL_TRANSACTION"):
                            with _financial_write(db, snapshots):
                                self.fail("deferred transaction accepted")
                    finally:
                        db.execute("ROLLBACK")
                    for changes, error in (
                        (dict(predecessor_financial_receipt="f" * 64),
                         "OPENING_FINANCIAL_PREDECESSOR_MISMATCH"),
                        (dict(expected_revision=2), "UNVERIFIED_OPENING_PREDECESSOR"),
                        (dict(origin_history_pin=(0, "f" * 64)), "ORIGIN_HISTORY_PIN_MISMATCH"),
                        (dict(origin_history_pin=None), "OPENING_ORIGIN_HISTORY_PIN_REQUIRED"),
                    ):
                        with self.subTest(changes=changes), self.assertRaisesRegex(Exception, error):
                            with _financial_write(db, snapshots) as owner:
                                _inspect_common_owner_opening_locked(db, owner=owner,
                                                                     **dict(args, **changes))
                        self.assertEqual(tuple(db.iterdump()), before)
                    # Re-pin each guarded fixture so the rejection is not
                    # attributable to a stale financial commitment.
                    for guard, token in (("CHECKING", "a" * 32), ("FATAL", None)):
                        with self.subTest(guard=guard), self.assertRaisesRegex(
                                ValueError, "OPENING_OBLIGATIONS_OR_HALT_UNRESOLVED"):
                            with _financial_write(db, snapshots) as owner:
                                owner.apply("financial", db.execute,
                                    "UPDATE reconciliation_guard SET state=?,token=? WHERE id=1",
                                    (guard, token))
                                changed = _financial_state_commitment_locked(db, catalog)
                                pinned = dict(args, predecessor_financial_receipt=changed,
                                              expected_evidence_receipt=self.pin(
                                                  "", "100000", cash="100000",
                                                  positions=[], predecessor=changed))
                                _inspect_common_owner_opening_locked(db, owner=owner, **pinned)
                        self.assertEqual(tuple(db.iterdump()), before)

                    # QA: use actual persisted, self-consistent checkpoint
                    # mismatches, not a mocked snapshot. Each copy is an
                    # isolated synthetic database; restore exact schema before
                    # reopening so a schema mismatch cannot explain refusal.
                    from alphora.session_equity import _policy_record
                    for label, proposed in (
                        ("policy", replace(prior.policy, daily_loss_fraction=D("0.01"))),
                        ("baseline", replace(prior.policy, starting_equity_usd=D("95000"))),
                    ):
                        with self.subTest(persisted_mismatch=label):
                            corrupt_path = Path(root) / (label + ".db")
                            with closing(fixture.connect(corrupt_path, journal)) as altered:
                                db.backup(altered)
                                literal, receipt, _ = _policy_record(proposed)
                                altered.execute("BEGIN IMMEDIATE")
                                names = ["session_equity_policy_no_update"]
                                if label == "baseline":
                                    names.append("session_equity_genesis_no_update")
                                definitions = []
                                for name in names:
                                    definitions.append(altered.execute(
                                        "SELECT sql FROM main.sqlite_master WHERE name=?",
                                        (name,)).fetchone()[0])
                                    altered.execute("DROP TRIGGER " + name)
                                altered.execute(
                                    "UPDATE session_equity_checkpoint "
                                    "SET policy_json=?,policy_receipt=?,opening_equity=? WHERE id=1",
                                    (literal, receipt, str(proposed.starting_equity_usd)))
                                if label == "baseline":
                                    altered.execute(
                                        "UPDATE session_equity_genesis SET opening_equity=? WHERE id=1",
                                        (str(proposed.starting_equity_usd),))
                                for definition in definitions:
                                    altered.execute(definition)
                                altered.execute("COMMIT")
                            with closing(fixture.connect(corrupt_path, journal)) as reopened:
                                actual = SessionEquityCheckpoint(reopened).snapshot()
                                self.assertEqual(actual.policy, proposed)
                                self.assertEqual(actual.opening_equity, proposed.starting_equity_usd)
                                self.assertFalse(actual.halted)
                                altered_before = tuple(reopened.iterdump())
                                reads = {"financial": lambda: tuple(reopened.iterdump())}
                                with self.assertRaisesRegex(
                                        FinancialTransactionError, "FINANCIAL_TRANSACTION_UNUSABLE"):
                                    with _financial_write(reopened, reads) as owner:
                                        changed = _financial_state_commitment_locked(reopened, catalog)
                                        pinned = dict(args, predecessor_financial_receipt=changed)
                                        # The consistency fence must fire
                                        # before checking the prospective
                                        # valuation/evidence digest.
                                        with self.assertRaisesRegex(ValueError,
                                                "OPENING_BOOK_CHECKPOINT_POLICY_OR_BASELINE_MISMATCH"):
                                            _inspect_common_owner_opening_locked(
                                                reopened, owner=owner, **pinned)
                                self.assertEqual(tuple(reopened.iterdump()), altered_before)
                                self.assertEqual(reopened.execute(
                                    "PRAGMA integrity_check").fetchall(), [("ok",)])
