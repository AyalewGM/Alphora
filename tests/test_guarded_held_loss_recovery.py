"""Guarded two-store loss recovery with a real non-flat accounting fixture.

Not an operational manager or mark-authentication test. The two writes are
intentionally separate commits; unresolved quarantine is never released.
"""
from decimal import Decimal as D
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from alphora.reservations import OfflineReservations
from alphora.risk import BuyProposal, PaperAccount
from alphora.session_equity import SessionEquityCheckpoint
from alphora.session_risk_binding import canonical_mark_vector_receipt


SESSION = "2026-11-02"
GENESIS = hashlib.sha256(b"genesis").hexdigest()
MARK = canonical_mark_vector_receipt(
    session_id=SESSION, observed_at=SESSION + "T15:00:00Z",
    source_receipt=hashlib.sha256(b"synthetic-held-loss").hexdigest(),
    marks={"SPY": D(80), "QQQ": D(50)})


CHILD = """
import os, sqlite3, sys
from pathlib import Path
from decimal import Decimal as D
from alphora.reservations import OfflineReservations
from alphora.risk import PaperAccount
from alphora.session_equity import SessionEquityCheckpoint

path, session, receipt, boundary, ready = sys.argv[1:]
book = OfflineReservations(path, session_id=session)
if not book.begin_reconciliation():
    raise RuntimeError("guard not acquired")
db = sqlite3.connect(path, isolation_level=None)
store = SessionEquityCheckpoint(db)
before = store.snapshot()
state = store.observe(session_id=session, equity=D(98000), receipt=receipt,
                      expected_revision=before.revision,
                      reconciled=True, marks_verified=True)
if not state.halted or db.in_transaction:
    raise RuntimeError("checkpoint loss not committed")
if boundary == "both":
    book.observe_daily_loss(PaperAccount(D(98000), D(100000), D(90000),
                                         D(-2000), session), reconciled=True)
elif boundary != "checkpoint":
    raise RuntimeError("unknown boundary")
Path(ready).touch()
if sys.stdin.read(1) != "x":
    raise RuntimeError("parent did not reach competing writer")
os._exit(73)
"""


class GuardedHeldLossRecoveryTests(unittest.TestCase):
    def test_competing_reservation_and_hard_exit_between_halt_commits(self):
        for boundary in ("checkpoint", "both"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "paper.sqlite"
                ready = Path(tmp) / "ready"
                initial = PaperAccount(D(100000), D(100000), D(100000), D(0), SESSION)
                stale = PaperAccount(D(100000), D(100000), D(90000), D(0), SESSION)
                loss = PaperAccount(D(98000), D(100000), D(90000), D(-2000), SESSION)
                proposal = BuyProposal("QQQ", D(2), D(50), D(49))
                book = OfflineReservations(path, session_id=SESSION)
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    store = SessionEquityCheckpoint(db)
                    store.bootstrap(SESSION, D(100000), GENESIS, proven_new_book=True)
                    before = store.snapshot()
                    book.reserve_buy("held", initial,
                                     BuyProposal("SPY", D(100), D(100), D(99)),
                                     reconciled=True)
                    # Reserve both while flat; preserve the existing containment
                    # against new BUYs after any position has been filled.
                    book.reserve_buy("working", initial, proposal, reconciled=True)
                    book.record_hypothetical_fill("held", "fill", 100, D(100))
                    original = book.snapshot()
                    self.assertEqual(original.cash, D(90000))
                    self.assertEqual(original.positions, (("SPY", 100, D(10000)),))
                    self.assertEqual(original.cash + D(100) * D(80), loss.equity)
                    self.assertFalse(book.terminal_halted())
                finally:
                    db.close()
                    book.close()

                child = subprocess.Popen(
                    [sys.executable, "-c", CHILD, str(path), SESSION, MARK,
                     boundary, str(ready)], cwd=Path(__file__).resolve().parents[1],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 20
                    while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(ready.exists(), "child did not reach committed boundary")
                    self.assertIsNone(child.poll())
                    # A separate writer runs while the first process is alive.
                    contender = OfflineReservations(path, session_id=SESSION)
                    try:
                        self.assertTrue(contender.reconciliation_guarded())
                        self.assertTrue(contender.snapshot().halted)
                        self.assertEqual(contender.terminal_halted(), boundary == "both")
                        for ident in ("working", "new"):
                            with self.assertRaisesRegex(ValueError, "PAPER_BOOK_HALTED"):
                                contender.reserve_buy(ident, stale, proposal, reconciled=True)
                        self.assertIsNone(contender.begin_reconciliation())
                        self.assertEqual(contender.snapshot().pending, original.pending)
                    finally:
                        contender.close()
                    stdout, stderr = child.communicate(input="x", timeout=30)
                    self.assertEqual(child.returncode, 73, stdout + stderr)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.communicate(timeout=30)

                reopened = OfflineReservations(path, session_id=SESSION)
                db = sqlite3.connect(path, isolation_level=None)
                try:
                    recovered = SessionEquityCheckpoint(db)
                    committed = recovered.snapshot()
                    self.assertTrue(committed.halted)
                    self.assertEqual(committed.last_equity, D(98000))
                    self.assertEqual(committed.last_mark_receipt, MARK)
                    self.assertEqual(reopened.terminal_halted(), boundary == "both")
                    guard = db.execute(
                        "SELECT state,token FROM reconciliation_guard WHERE id=1"
                    ).fetchone()
                    self.assertEqual(guard[0], "CHECKING")
                    self.assertIsNotNone(guard[1])
                    # Exact receipt replay and the existing book observer
                    # converge both permanent halts without clearing quarantine.
                    self.assertEqual(recovered.observe(
                        session_id=SESSION, equity=D(98000), receipt=MARK,
                        expected_revision=before.revision, reconciled=True,
                        marks_verified=True), committed)
                    reopened.observe_daily_loss(loss, reconciled=True)
                    self.assertTrue(reopened.terminal_halted())
                    reopened.observe_daily_loss(stale, reconciled=True)
                    self.assertTrue(reopened.terminal_halted())
                    self.assertTrue(recovered.snapshot().halted)
                    self.assertEqual(db.execute(
                        "SELECT state,token FROM reconciliation_guard WHERE id=1"
                    ).fetchone(), guard)
                    self.assertEqual(db.execute(
                        "SELECT id FROM buy_intents ORDER BY id").fetchall(),
                        [("held",), ("working",)])
                    current = reopened.snapshot()
                    self.assertEqual(current.cash, original.cash)
                    self.assertEqual(current.pending, original.pending)
                    self.assertEqual(current.positions, original.positions)
                finally:
                    db.close()
                    reopened.close()
