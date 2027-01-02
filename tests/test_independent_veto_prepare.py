"""Component tests for pre-armed veto evidence; no manager integration."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora._independent_veto_prepare import (
    _DDL, _observe_veto, _prepare_veto,
)
from alphora.reservations import OfflineReservations

PORTFOLIO = "test-portfolio"
TOKEN = "reconciliation-one"
SESSION = "2026-11-02"

CHILD = """
import os, sys
from alphora._independent_veto_prepare import _prepare_veto
from alphora.reservations import OfflineReservations
veto, book_path, case = sys.argv[1:]
_prepare_veto(veto, portfolio="test-portfolio", token="reconciliation-one")
if case == "before_book":
    os._exit(73)
book = OfflineReservations(book_path, session_id="2026-11-02", storage_mode="reopen")
prefix = "TEMP " if case == "temporary" else ""
if case == "both_rejected":
    # Preserve the failure where neither local transition can persist.
    book._db.execute("CREATE TRIGGER guard_side_effect BEFORE UPDATE "
        "ON reconciliation_guard BEGIN SELECT RAISE(IGNORE); END")
else:
    book._db.execute("CREATE " + prefix + "TRIGGER guard_side_effect "
        "AFTER UPDATE ON reconciliation_guard WHEN NEW.state='CHECKING' "
        "BEGIN UPDATE book_meta SET value=value WHERE key='cash'; END")
try:
    book.begin_reconciliation()
except ValueError as exc:
    if str(exc) != "GUARD_POSTCONDITION_FAILED":
        raise
else:
    os._exit(70)
os._exit(73)
"""


def _provision(path, journal):
    # Test fixture only: registration/provisioning is not a component API.
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=" + journal)
        db.execute(_DDL)
        db.execute("INSERT INTO veto_prepare_v1 VALUES (1,?,0,'CLEAR',NULL)",
                   (PORTFOLIO,))
        db.commit()


class IndependentVetoPrepareTests(unittest.TestCase):
    def test_reopen_after_actual_guard_failure_and_abrupt_death(self):
        for journal in ("DELETE", "WAL"):
            for case in ("before_book", "persistent", "temporary", "both_rejected"):
                with self.subTest(journal=journal, case=case), tempfile.TemporaryDirectory() as tmp:
                    veto, bp = Path(tmp) / "veto.sqlite", Path(tmp) / "book.sqlite"
                    _provision(veto, journal)
                    book = OfflineReservations(bp, session_id=SESSION)
                    book.close()
                    with closing(sqlite3.connect(bp)) as db:
                        db.execute("PRAGMA journal_mode=" + journal)
                    child = subprocess.run([sys.executable, "-c", CHILD, str(veto), str(bp), case],
                                           capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                    with closing(sqlite3.connect(bp)) as db:
                        db.execute("DROP TRIGGER IF EXISTS guard_side_effect")
                        db.commit()
                        # The conditional trigger permits the new local FATAL
                        # fallback; before-book death and double rejection
                        # still leave no local veto. In every case the
                        # independently prepared PENDING record must survive.
                        expected = ("FATAL" if case in ("persistent", "temporary")
                                    else "CLEAR")
                        self.assertEqual(db.execute(
                            "SELECT state,token FROM reconciliation_guard").fetchall(),
                            [(expected, None)])
                        self.assertEqual(db.execute("SELECT value FROM book_meta WHERE key='cash'").fetchall(),
                                         [("100000",)])
                    self.assertEqual(_observe_veto(veto, portfolio=PORTFOLIO),
                                     (1, "PENDING", TOKEN))
                    self.assertEqual(_prepare_veto(veto, portfolio=PORTFOLIO, token=TOKEN),
                                     (1, "PENDING", TOKEN))
                    with self.assertRaises(ValueError):
                        _prepare_veto(veto, portfolio=PORTFOLIO, token="different-owner")

    def test_missing_wrong_identity_or_altered_authority_never_means_clear(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "veto.sqlite"
                with self.assertRaises(sqlite3.Error):
                    _prepare_veto(path, portfolio=PORTFOLIO, token=TOKEN)
                self.assertFalse(path.exists())
                _provision(path, journal)
                self.assertEqual(_observe_veto(path, portfolio=PORTFOLIO), (0, "CLEAR", None))
                with self.assertRaises(ValueError):
                    _observe_veto(path, portfolio="wrong-portfolio")
                with closing(sqlite3.connect(path)) as db:
                    db.execute("CREATE TRIGGER reject_prepare BEFORE UPDATE ON veto_prepare_v1 "
                               "BEGIN SELECT RAISE(IGNORE); END")
                    db.commit()
                with self.assertRaises(ValueError):
                    _prepare_veto(path, portfolio=PORTFOLIO, token=TOKEN)
                with self.assertRaises(ValueError):
                    _observe_veto(path, portfolio=PORTFOLIO)

    def test_competing_writer_is_not_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "veto.sqlite"
            _provision(path, "WAL")
            with closing(sqlite3.connect(path)) as db:
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    _observe_veto(path, portfolio=PORTFOLIO)
                with self.assertRaises(sqlite3.OperationalError):
                    _prepare_veto(path, portfolio=PORTFOLIO, token=TOKEN)
                db.rollback()
            self.assertEqual(_prepare_veto(path, portfolio=PORTFOLIO, token=TOKEN),
                             (1, "PENDING", TOKEN))
