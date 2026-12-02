"""Synthetic separate SQLite journal: ordering, not independent trust."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora.session_checkpoint_intent import IntentGuardedCheckpointStore
from alphora.session_combined_checkpoint import CombinedCheckpointIdentity
from test_session_authority_checkpoint_admission import Store, Gate


class Journal:
    # Explicit fixture enrollment only; no production retention claim.
    def __init__(self, path, identity, *, enroll=False, fail=None):
        self.path, self.fail = path, fail
        self.identity = repr(identity.fields())
        if enroll:
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE intent (identity TEXT PRIMARY KEY, "
                           "phase TEXT, attempt TEXT, ticket TEXT, revision INTEGER, "
                           "prior TEXT, successor TEXT)")
                db.execute("INSERT INTO intent VALUES (?,'CLEAR',NULL,NULL,NULL,NULL,NULL)",
                           (self.identity,))

    def state(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT phase,attempt,ticket,revision,prior,successor "
                              "FROM intent WHERE identity=?", (self.identity,)).fetchone()

    def _cas(self, identity, phase, sql, args):
        if repr(identity.fields()) != self.identity or self.fail == phase:
            return False
        with sqlite3.connect(self.path) as db:
            count = db.execute(sql, args + (self.identity,)).rowcount
        return count == 1

    def start(self, identity, attempt):
        return self._cas(identity, "start", "UPDATE intent SET phase='STARTED', "
                         "attempt=?,ticket=NULL,revision=NULL,prior=NULL,successor=NULL "
                         "WHERE phase IN ('CLEAR','COMPLETE') AND identity=?", (attempt,))

    def bind(self, identity, attempt, claim):
        return self._cas(identity, "bind", "UPDATE intent SET phase='BOUND', "
                         "ticket=?,revision=?,prior=? WHERE phase='STARTED' "
                         "AND attempt=? AND identity=?",
                         (claim.ticket, claim.revision, claim.expected_digest, attempt))

    def prepare(self, identity, attempt, claim, successor):
        return self._cas(identity, "prepare", "UPDATE intent SET phase='PREPARED', "
                         "successor=? WHERE phase='BOUND' AND attempt=? AND ticket=? "
                         "AND revision=? AND prior=? AND identity=?",
                         (successor, attempt, claim.ticket, claim.revision, claim.expected_digest))

    def complete(self, identity, attempt, claim, successor):
        return self._cas(identity, "complete", "UPDATE intent SET phase='COMPLETE' "
                         "WHERE phase='PREPARED' AND attempt=? AND ticket=? "
                         "AND revision=? AND prior=? AND successor=? AND identity=?",
                         (attempt, claim.ticket, claim.revision, claim.expected_digest, successor))


class CheckpointIntentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.provider = str(Path(tmp.name) / "provider.sqlite")
        self.gate_path = str(Path(tmp.name) / "gate.sqlite")
        self.journal_path = str(Path(tmp.name) / "journal.sqlite")
        self.identity = CombinedCheckpointIdentity("a"*64,"b"*64,1,"c"*64,"d"*64)
        store = Store(self.provider, provision=True)
        with store.transaction() as tx:
            self.initial = tx.checkpoint_digest()
        self.gate = Gate(self.gate_path, self.identity.authority_id, initial=self.initial)
        Journal(self.journal_path, self.identity, enroll=True)

    def journal(self, **kw):
        return Journal(self.journal_path, self.identity, **kw)

    def wrapper(self, *, store=None, gate=None, journal=None):
        return IntentGuardedCheckpointStore(
            store or Store(self.provider), gate or Gate(self.gate_path, self.identity.authority_id),
            journal or self.journal(), pinned_identity=self.identity)

    def digest(self):
        with Store(self.provider).transaction() as tx:
            return tx.checkpoint_digest()

    def assert_cold_blocked(self):
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("unresolved attempt admitted")

    def test_claim_and_intended_successor_retained_after_provider_reply_loss(self):
        with self.assertRaisesRegex(RuntimeError, "provider commit reply lost"):
            with self.wrapper(store=Store(self.provider, lost_reply=True)).transaction() as tx:
                self.assertEqual(self.journal().state()[0], "BOUND")
                tx.halt()
        phase, attempt, ticket, revision, prior, successor = self.journal().state()
        self.assertEqual((phase, revision, prior, successor),
                         ("PREPARED", 0, self.initial, self.digest()))
        self.assertEqual(ticket, self.gate.state()[2])
        self.assertNotEqual(successor, prior)
        self.assert_cold_blocked()

    def test_unknown_begin_outcome_retains_marker_before_effect(self):
        gate, journal = self.gate, self.journal()
        class LostBegin:
            def begin_checkpoint(_, authority):
                if journal.state()[0] != "STARTED":
                    raise AssertionError("missing durable marker")
                gate.begin_checkpoint(authority)
                raise RuntimeError("begin reply lost")
        with self.assertRaisesRegex(RuntimeError, "begin reply lost"):
            with self.wrapper(gate=LostBegin()).transaction():
                self.fail("unknown begin admitted")
        self.assertEqual(self.journal().state()[0], "STARTED")
        self.assertIsNotNone(self.gate.state()[2])
        self.assertEqual(self.digest(), self.initial)
        self.assert_cold_blocked()

    def test_prepare_failure_rolls_back_provider_and_retains_claim(self):
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper(journal=self.journal(fail="prepare")).transaction() as tx:
                tx.halt()
        self.assertEqual(self.digest(), self.initial)
        self.assertEqual(self.journal().state()[0], "BOUND")
        self.assertIsNotNone(self.gate.state()[2])
        self.assert_cold_blocked()

    def test_lost_confirm_retains_prepared_evidence_even_when_gate_clear(self):
        with self.assertRaisesRegex(RuntimeError, "gate commit reply lost"):
            with self.wrapper(gate=Gate(self.gate_path, self.identity.authority_id,
                                        lost_reply=True)).transaction() as tx:
                tx.halt()
        self.assertEqual(self.gate.state(), (1, self.digest(), None))
        self.assertEqual(self.journal().state()[0], "PREPARED")
        self.assertEqual(self.journal().state()[-1], self.digest())
        self.assert_cold_blocked()

    def test_success_and_next_attempt_and_failed_complete(self):
        with self.wrapper().transaction() as tx:
            tx.tick()
        self.assertEqual(self.journal().state()[0], "COMPLETE")
        self.assertEqual(self.gate.state(), (1, self.digest(), None))
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper(journal=self.journal(fail="complete")).transaction() as tx:
                tx.halt()
        self.assertEqual(self.gate.state(), (2, self.digest(), None))
        self.assertEqual(self.journal().state()[0], "PREPARED")
        self.assert_cold_blocked()
