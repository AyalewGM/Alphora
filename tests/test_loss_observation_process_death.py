"""Hard process death at an isolated checkpoint observation boundary.

Uses the existing durable accounting guard on the same physical database.
Synthetic mark inputs and separate connections are deliberate: this is not
operational OMS ownership, non-genesis book rollover or mark authentication.
"""
from decimal import Decimal as D
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint


SESSION = "2026-11-02"
GENESIS = hashlib.sha256(b"genesis").hexdigest()
LOSS = hashlib.sha256(b"synthetic-loss").hexdigest()

# No finally, interpreter shutdown or connection close at the fault point.
CHILD = """
import os, sqlite3, sys
from decimal import Decimal as D
from alphora.reservations import OfflineReservations
from alphora.session_equity import SessionEquityCheckpoint

path, session, receipt, boundary = sys.argv[1:]
book = OfflineReservations(path, session_id=session)
if not book.begin_reconciliation():
    raise RuntimeError("guard was not acquired")
db = sqlite3.connect(path, isolation_level=None)
store = SessionEquityCheckpoint(db)
before = store.snapshot()
db.execute("BEGIN IMMEDIATE")
state = store.observe(session_id=session, equity=D("98000"),
                      receipt=receipt, expected_revision=before.revision,
                      reconciled=True, marks_verified=True)
if not state.halted:
    raise RuntimeError("inclusive loss boundary not enforced")
if boundary == "after":
    db.commit()
elif boundary != "before":
    raise RuntimeError("unknown fault boundary")
os._exit(73)
"""


class LossObservationProcessDeathTests(unittest.TestCase):
    def test_committed_guard_survives_death_on_both_sides_of_loss_commit(self):
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "paper.sqlite"
                account = PaperAccount(D("100000"), D("100000"), D("100000"),
                                       D(0), SESSION)
                book = OfflineReservations(path, session_id=SESSION)
                try:
                    book.reserve_buy("existing", account,
                                     BuyProposal("SPY", D(2), D(50), D(49)),
                                     reconciled=True)
                    original_book = book.snapshot()
                    self.assertFalse(original_book.halted)
                finally:
                    book.close()
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    store = SessionEquityCheckpoint(db)
                    store.bootstrap(SESSION, D("100000"), GENESIS,
                                             proven_new_book=True)
                    # Read back instead of depending on the bootstrap return contract.
                    before = store.snapshot()
                finally:
                    db.close()

                child = subprocess.run(
                    [sys.executable, "-c", CHILD, str(path), SESSION, LOSS, boundary],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)

                reopened = OfflineReservations(path, session_id=SESSION)
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    recovered = SessionEquityCheckpoint(db)
                    state = recovered.snapshot()
                    guard = db.execute(
                        "SELECT state,token FROM reconciliation_guard WHERE id=1"
                    ).fetchone()
                    self.assertEqual(guard[0], "CHECKING")
                    self.assertIsNotNone(guard[1])
                    self.assertTrue(reopened.reconciliation_guarded())
                    self.assertIsNone(reopened.begin_reconciliation())
                    if boundary == "before":
                        self.assertEqual(state, before)
                        self.assertFalse(state.halted)
                    else:
                        self.assertTrue(state.halted)
                        self.assertEqual(state.last_equity, D("98000"))
                        self.assertEqual(state.last_mark_receipt, LOSS)
                        self.assertEqual(state.revision, before.revision + 1)
                    # Even an otherwise valid fresh BUY must not use the old
                    # unhalted account evidence while the guard is unresolved.
                    with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                        reopened.reserve_buy("new", account,
                                             BuyProposal("QQQ", D(1), D(50), D(49)),
                                             reconciled=True)
                    self.assertEqual(db.execute(
                        "SELECT id FROM buy_intents ORDER BY id").fetchall(),
                        [("existing",)])
                    snap = reopened.snapshot()
                    self.assertEqual(snap.cash, original_book.cash)
                    self.assertEqual(snap.pending, original_book.pending)
                    self.assertEqual(db.execute(
                        "SELECT state,token FROM reconciliation_guard WHERE id=1"
                    ).fetchone(), guard)

                    # Replay under quarantine is checkpoint evidence only,
                    # not authorization to clear the guard or admit an order.
                    args = dict(session_id=SESSION, equity=D("98000"), receipt=LOSS,
                                expected_revision=before.revision,
                                reconciled=True, marks_verified=True)
                    committed = recovered.observe(**args)
                    self.assertTrue(committed.halted)
                    self.assertEqual(committed.revision, before.revision + 1)
                    if boundary == "after":
                        self.assertEqual(committed, state)
                    self.assertEqual(recovered.observe(**args), committed)
                    self.assertTrue(reopened.reconciliation_guarded())
                finally:
                    db.close()
                    reopened.close()
