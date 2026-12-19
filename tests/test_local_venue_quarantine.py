"""Scoped owner quarantine persistence; not an installed recovery test."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._scoped_financial_transaction import _scoped_financial_write
from alphora.broker._local_venue_quarantine import (
    QUARANTINE_TABLES, _LocalVenueQuarantine, _install_local_venue_quarantine,
)


class LocalVenueQuarantineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "venue.sqlite"
        self.reopen()
        self.db.execute("BEGIN IMMEDIATE")
        _install_local_venue_quarantine(self.db)
        self.db.execute("COMMIT")
        self.at = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)

    def reopen(self):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.quarantine = _LocalVenueQuarantine(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def writer(self):
        return _scoped_financial_write(
            self.db, {"quarantine": self.quarantine.snapshot},
            {"quarantine": QUARANTINE_TABLES})

    def record(self, tx, **overrides):
        fields = dict(capture_id="observation-a", captured_at=self.at,
                      envelope_format="local-v1", reason="MALFORMED",
                      payload=b"\x00\xff")
        fields.update(overrides)
        return tx.apply("quarantine", self.quarantine.record, **fields)

    def test_exact_bytes_and_replay_survive_reopen(self):
        with self.writer() as tx:
            self.assertTrue(self.record(tx))
            self.assertTrue(self.record(tx, payload=b""))
        saved = self.quarantine.snapshot()
        self.db.close()
        self.reopen()
        with self.writer() as tx:
            self.assertFalse(self.record(tx))
            self.assertFalse(self.record(
                tx, payload=b"", captured_at=self.at.astimezone(
                    timezone(timedelta(hours=-5)))))
        self.assertEqual(saved, self.quarantine.snapshot())
        self.assertEqual({r[5] for r in saved}, {b"", b"\x00\xff"})

    def test_conflicting_payloads_and_metadata_are_not_overwritten(self):
        with self.writer() as tx:
            self.record(tx)
            self.record(tx, payload=b"different", reason="CONFLICT")
            self.record(tx, reason="PARTIAL")
            self.record(tx, envelope_format="local-v2")
        rows = self.quarantine.snapshot()
        self.assertEqual(len(rows), 4)
        self.assertEqual({r[0] for r in rows}, {"observation-a"})
        self.assertEqual(len({r[1] for r in rows}), 4)

    def test_projection_rollback_does_not_erase_committed_capture(self):
        with self.writer() as tx:
            self.record(tx)
        saved = self.quarantine.snapshot()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.writer() as tx:
                self.record(tx, payload=b"provisional")
                raise RuntimeError("abort")
        self.db.close()
        self.reopen()
        self.assertEqual(saved, self.quarantine.snapshot())

    def test_invalid_metadata_and_missing_transaction_refused(self):
        with self.assertRaisesRegex(ValueError, "TRANSACTION_REQUIRED"):
            self.quarantine.record(
                capture_id="a", captured_at=self.at, envelope_format="local-v1",
                reason="MALFORMED", payload=b"x")
        for fields in ({"reason": "RESOLVED"}, {"payload": "not bytes"},
                       {"capture_id": ""}, {"captured_at": self.at.replace(tzinfo=None)}):
            with self.assertRaises(ValueError):
                with self.writer() as tx:
                    self.record(tx, **fields)
            self.assertEqual(self.quarantine.snapshot(), ())

    def test_budget_exact_replay_and_new_capture_at_capacity(self):
        self.quarantine = _LocalVenueQuarantine(self.db, budget=(2, 4, 5))
        with self.writer() as tx:
            self.assertTrue(self.record(tx, payload=b"abcd"))
            self.assertTrue(self.record(tx, payload=b"e"))
        saved = self.quarantine.snapshot()
        with self.writer() as tx:
            self.assertFalse(self.record(tx, payload=b"abcd"))
        for fields in ({"payload": b""}, {"payload": b"abcdef"}):
            with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
                with self.writer() as tx:
                    self.record(tx, **fields)
            self.assertEqual(saved, self.quarantine.snapshot())
        self.db.close()
        self.reopen()
        self.quarantine = _LocalVenueQuarantine(self.db, budget=(2, 4, 5))
        self.assertEqual(saved, self.quarantine.snapshot())

    def test_budget_total_and_oversized_existing_evidence_fail_closed(self):
        self.quarantine = _LocalVenueQuarantine(self.db, budget=(4, 4, 5))
        with self.writer() as tx:
            self.record(tx, payload=b"abcd")
        saved = self.quarantine.snapshot()
        with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
            with self.writer() as tx:
                self.record(tx, payload=b"ef")
        self.assertEqual(saved, self.quarantine.snapshot())
        for budget in ((4, 3, 5), (4, 2, 2)):
            self.quarantine = _LocalVenueQuarantine(self.db, budget=budget)
            with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
                self.quarantine.snapshot()
            with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
                with self.writer():
                    self.fail("owner opened despite existing over-budget evidence")
            self.assertFalse(self.db.in_transaction)
        self.quarantine = _LocalVenueQuarantine(self.db, budget=(4, 4, 5))
        self.assertEqual(saved, self.quarantine.snapshot())

    def test_budget_existing_row_and_aggregate_limits_and_invalid_inputs(self):
        with self.writer() as tx:
            self.record(tx, payload=b"abc")
            self.record(tx, payload=b"def")
        saved = self.quarantine.snapshot()
        for budget in ((1, 3, 6), (2, 3, 5)):
            bounded = _LocalVenueQuarantine(self.db, budget=budget)
            with self.assertRaisesRegex(ValueError, "BUDGET_EXCEEDED"):
                bounded.snapshot()
        for budget in ((True, 3, 6), (1, 4, 3), (0, 3, 6),
                       (1, 3, 2**31), (1, 3), [1, 3, 6]):
            with self.assertRaisesRegex(ValueError, "INVALID_LOCAL_VENUE_CAPTURE_BUDGET"):
                _LocalVenueQuarantine(self.db, budget=budget)
        self.assertEqual(saved, self.quarantine.snapshot())


if __name__ == "__main__":
    unittest.main()
