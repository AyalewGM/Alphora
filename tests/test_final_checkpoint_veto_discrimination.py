"""Discriminate the final checkpoint veto from the independent no-DML fence.

Synthetic local owner only. The mutation control suppresses the final veto
inside one test, never production; the independent no-DML fence must reject.
"""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import alphora._local_buy_admission as admission
from alphora._financial_transaction import FinancialTransactionError
from alphora.session_equity import SessionEquityCheckpoint
import test_checkpoint_admission_pin_regressions as fixture


class FinalCheckpointVetoDiscrimination(unittest.TestCase):
    def test_final_veto_and_independent_no_dml_fence(self):
        for journal in ("DELETE", "WAL"):
            for scenario in ("no_loss", "late_loss", "late_loss_skip_final_veto",
                             "late_clear_mark", "late_same_equity_revision"):
                with self.subTest(journal=journal, scenario=scenario), \
                        tempfile.TemporaryDirectory() as root:
                    path = Path(root) / "financial.db"
                    fixture._create_financial_store(
                        path, session_id=fixture.SESSION,
                        venue_config=fixture.CONFIG,
                        checkpoint_opening_receipt=fixture.OPENING)
                    late = scenario != "no_loss"
                    skip = scenario == "late_loss_skip_final_veto"
                    loss = scenario in ("late_loss", "late_loss_skip_final_veto")
                    same_equity = scenario == "late_same_equity_revision"
                    events = []
                    phase = "early"
                    original = admission._require_checkpoint_buy_veto

                    def instrument(tx, db, session, *, account=None):
                        if phase == "final" and skip:
                            events.append((phase, "suppressed"))
                            return
                        try:
                            original(tx, db, session, account=account)
                        except FinancialTransactionError:
                            events.append((phase, "rejected"))
                            raise
                        else:
                            events.append((phase, "accepted"))

                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        old = fixture.pin(db)
                        before = tuple(db.iterdump())
                        parts = fixture.components(db)
                        with patch.object(admission, "_require_checkpoint_buy_veto",
                                          side_effect=instrument):
                            def run():
                                nonlocal phase
                                with fixture.owner(db, parts, old) as tx:
                                    created, book = fixture.admit(tx, parts)
                                    self.assertEqual(created.status, "CREATED")
                                    self.assertEqual(book.reserved_cash, D(5001))
                                    if late:
                                        state = tx.apply(
                                            "session_checkpoint",
                                            SessionEquityCheckpoint(db)._observe_in_transaction,
                                            session_id=fixture.SESSION,
                                            equity=D("98000" if loss else
                                                     "100000" if same_equity else "99000"),
                                            receipt=fixture.MARK,
                                            expected_revision=0, reconciled=True,
                                            marks_verified=True)
                                        self.assertEqual(state.halted, loss)
                                        self.assertEqual(state.revision, old[0].revision + 1)
                                    phase = "final"

                            if late:
                                with self.assertRaisesRegex(
                                        FinancialTransactionError,
                                        "^FRESH_LOCAL_BUY_ADMISSION_MISMATCH$"):
                                    run()
                            else:
                                run()
                        self.assertFalse(db.in_transaction)

                    # A removed final veto is detected here, even when the
                    # generic no-DML fence still rejects the late transaction.
                    self.assertEqual(events, [
                        ("early", "accepted"), ("early", "accepted"),
                        ("final", "suppressed" if skip else
                         "rejected" if late and not same_equity else "accepted")])
                    with closing(fixture.connect(path, journal)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),
                                         (journal.lower(),))
                        self.assertEqual(fixture.pin(db), old)
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),
                                         [("ok",)])
                        expected_count = 0 if late else 1
                        for table in ("orders", "buy_intents"):
                            self.assertEqual(db.execute(
                                "SELECT COUNT(*) FROM main." + table).fetchone(),
                                (expected_count,))
                        if late:
                            self.assertEqual(tuple(db.iterdump()), before)
