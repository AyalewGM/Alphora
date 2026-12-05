"""Offline pending recovery reference. No runtime release or independent trust.

The provider receipt is committed with the financial mutation or with a
savepoint rollback under the same provider write fence. A matching digest
alone is NOT rollback evidence. A crash before a receipt is durable remains
quarantined. The synthetic authority and journal share a SQLite domain;
the proof oracle and provider receipt are not independently administered.
"""
from contextlib import closing, contextmanager
import hashlib
import json
from secrets import token_hex
import sqlite3
import unittest

from alphora.session_authority_checkpoint_admission import CheckpointTicket
from alphora.session_authority_contract import _canonical
from alphora.session_checkpoint_attempt import (
    CorrelatedIntentGuardedStore, attempt_reply_bytes,
)
import test_session_checkpoint_durable_attempt as durable


def digest(db):
    rows = db.execute("SELECT clock,halted FROM state").fetchall()
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


class ReceiptStore:
    """Synthetic transaction provider, with positive attempt outcome evidence."""
    def __init__(self, path, journal, *, lost=False):
        self.path, self.journal, self.lost = path, journal, lost

    @contextmanager
    def transaction(self):
        failure = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            phase, attempt, ticket, rev, prior, successor = self.journal.state()
            if phase != "BOUND" or successor is not None or digest(db) != prior:
                raise ValueError("RECEIPT_BOUND_REQUIRED")
            db.execute("SAVEPOINT financial")
            class Tx:
                def checkpoint_digest(self):
                    return digest(db)

                def halt(self):
                    db.execute("UPDATE state SET clock=1, halted=1")

                def tick(self):
                    db.execute("UPDATE state SET clock=clock+1")
            try:
                yield Tx()
            except Exception as exc:
                db.execute("ROLLBACK TO financial")
                db.execute("RELEASE financial")
                # A positive receipt, not inferred from absence or digest.
                if self.journal.state() != (phase, attempt, ticket, rev, prior, None):
                    raise
                failure = exc
                outcome, final = "ABORTED", prior
            else:
                db.execute("RELEASE financial")
                final = digest(db)
                if self.journal.state() != ("PREPARED", attempt, ticket, rev, prior, final):
                    raise ValueError("RECEIPT_PREPARED_REQUIRED")
                outcome = "COMMITTED"
            db.execute("INSERT INTO provider_receipts VALUES (?,?,?,?,?,?,?)",
                       (self.journal.identity, attempt, ticket, rev, prior, final, outcome))
        if failure is not None:
            raise failure
        if self.lost:
            raise RuntimeError("provider commit reply lost")


def recover_pending_reference(provider, authority, verify, *, before_commit=None):
    """Resolve only exact current pending intent with explicit provider receipt."""
    identity = authority.identity
    with closing(sqlite3.connect(provider)) as source, source:
        source.execute("BEGIN IMMEDIATE")
        observed = digest(source)
        with authority.transaction(identity) as (db, row):
            state = db.execute(
                "SELECT phase,attempt,ticket,revision,prior,successor FROM intent "
                "WHERE identity=?", (authority.key,)).fetchone()
            if state is None or state[0] not in ("BOUND", "PREPARED"):
                raise ValueError("RECOVERY_NOT_PENDING")
            phase, attempt, ticket, rev, prior, successor = state
            claim = CheckpointTicket(ticket, rev, prior)
            claim.validate()
            if authority.pending_claim(db, row, attempt) != claim:
                raise ValueError("RECOVERY_CLAIM_MISMATCH")
            receipt = source.execute(
                "SELECT ticket,revision,prior,final,outcome FROM provider_receipts "
                "WHERE identity=? AND attempt=?", (authority.key, attempt)).fetchone()
            if phase == "BOUND" and successor is None:
                final, outcome = prior, "ABORTED"
            elif phase == "PREPARED" and successor is not None:
                final, outcome = successor, "COMMITTED"
            else:
                raise ValueError("RECOVERY_PHASE_MISMATCH")
            if receipt != (ticket, rev, prior, final, outcome) or observed != final:
                raise ValueError("RECOVERY_RECEIPT_MISMATCH")
            # Authenticate current pending claim and exact resolution decision.
            challenge = token_hex(32)
            pending_message = attempt_reply_bytes(
                identity, attempt, challenge, claim, action="INSPECT_PENDING")
            pending_proof = authority.proof(attempt, challenge, claim, "INSPECT_PENDING")
            decision = _canonical(["alphora.fixture.pending-resolution.v1",
                                   identity.fields(), challenge, attempt, ticket,
                                   rev, prior, final, outcome])
            decision_proof = authority.oracle.issue(identity, decision)
            for message, proof in ((pending_message, pending_proof),
                                   (decision, decision_proof)):
                if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                        or verify(identity.gate_identity_digest, message, proof) is not True):
                    raise ValueError("RECOVERY_UNAUTHENTICATED")
            # Preserve original claim; abort is not a successful financial commit.
            db.execute("INSERT INTO resolutions VALUES (?,?,?,?,?,?,?)",
                       (authority.key, attempt, ticket, rev, prior, final, outcome))
            if outcome == "COMMITTED":
                count = db.execute(
                    "UPDATE attempts SET successor=? WHERE attempt=? AND ticket=? "
                    "AND revision=? AND prior=? AND successor IS NULL",
                    (final, attempt, ticket, rev, prior)).rowcount
                if count != 1:
                    raise ValueError("RECOVERY_CAS")
            count = db.execute(
                "UPDATE gate SET revision=revision+1,digest=?,pending=NULL "
                "WHERE identity=? AND revision=? AND digest=? AND pending=?",
                (final, authority.key, rev, prior, attempt)).rowcount
            if count != 1:
                raise ValueError("RECOVERY_CAS")
            count = db.execute(
                "UPDATE intent SET phase='COMPLETE',successor=? WHERE identity=? "
                "AND phase=? AND attempt=? AND ticket=? AND revision=? "
                "AND prior=? AND successor IS ?",
                (final, authority.key, phase, attempt, ticket, rev, prior, successor)).rowcount
            if count != 1:
                raise ValueError("RECOVERY_CAS")
            if before_commit is not None:
                before_commit()


class PendingRecoveryReferenceTests(unittest.TestCase):
    setUp = durable.DurableCorrelationTests.setUp
    journal = durable.DurableCorrelationTests.journal
    digest = durable.DurableCorrelationTests.digest
    provision = durable.DurableCorrelationTests.provision
    transport = durable.DurableCorrelationTests.transport
    adapter = durable.DurableCorrelationTests.adapter
    wrapper = durable.DurableCorrelationTests.wrapper

    def setup_receipts(self):
        self.provision()
        self.journal_path = str(self.authority)
        durable.intent_fixture.Journal(self.journal_path, self.identity, enroll=True)
        for path, table in ((self.provider, "provider_receipts"),
                            (self.authority, "resolutions")):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(f"CREATE TABLE {table} (identity TEXT, attempt TEXT PRIMARY KEY, "
                           "ticket TEXT, revision INTEGER, prior TEXT, final TEXT, outcome TEXT)")

    def guarded(self, *, lost=False):
        return CorrelatedIntentGuardedStore(
            ReceiptStore(self.provider, self.journal(), lost=lost),
            self.adapter(), self.journal(), pinned_identity=self.identity)

    def aborted(self):
        self.setup_receipts()
        # Existing safety halt must survive even a failed protective mutation.
        with self.wrapper().transaction() as tx:
            tx.halt()
        with self.assertRaisesRegex(RuntimeError, "dispatch refusal"):
            with self.guarded().transaction() as tx:
                tx.tick()
                raise RuntimeError("dispatch refusal")
        self.assertEqual(self.journal().state()[0], "BOUND")

    def recover(self, **kw):
        recover_pending_reference(self.provider, self.transport(),
                                  kw.pop("verify", self.oracle.verify), **kw)

    def assert_blocked(self, before):
        self.assertEqual(self.journal().state(), before)
        with self.assertRaisesRegex(ValueError, "INTENT_NOT_CONFIRMED"):
            with self.wrapper().transaction():
                self.fail("unresolved admission")

    def test_bound_abort_positive_receipt_preserves_existing_halt(self):
        self.aborted()
        _, attempt, ticket, rev, prior, _ = self.journal().state()
        self.recover()
        self.assertEqual(self.journal().state(), ("COMPLETE", attempt, ticket, rev, prior, prior))
        self.assertEqual(self.transport().snapshot()[0], (rev+1, prior, None))
        with closing(sqlite3.connect(self.authority)) as db:
            self.assertEqual(db.execute("SELECT outcome FROM resolutions").fetchall(), [("ABORTED",)])
            self.assertIsNone(db.execute("SELECT successor FROM attempts WHERE attempt=?",
                                         (attempt,)).fetchone()[0])
        with self.assertRaisesRegex(ValueError, "ATTEMPT_REPLAY"):
            self.adapter().begin_attempt(self.identity, attempt)
        with self.wrapper().transaction() as tx:
            self.assertEqual(tx.checkpoint_digest(), prior)
        with closing(sqlite3.connect(self.provider)) as db:
            self.assertEqual(db.execute("SELECT clock,halted FROM state").fetchall(), [(1,1)])

    def test_prepared_commit_lost_reply_preserves_halt_and_receipt(self):
        self.setup_receipts()
        with self.assertRaisesRegex(RuntimeError, "provider commit reply lost"):
            with self.guarded(lost=True).transaction() as tx:
                tx.halt()
        before = self.journal().state()
        self.assertEqual(before[0], "PREPARED")
        self.recover()
        self.assertEqual(self.journal().state(), ("COMPLETE", *before[1:]))
        self.assertEqual(self.transport().snapshot()[0], (1, before[-1], None))
        self.assertEqual(self.digest(), before[-1])
        with closing(sqlite3.connect(self.authority)) as db:
            self.assertEqual(db.execute("SELECT outcome FROM resolutions").fetchall(), [("COMMITTED",)])

    def test_equal_predecessor_without_exact_receipt_stays_blocked(self):
        self.aborted()
        before = self.journal().state()
        with closing(sqlite3.connect(self.provider)) as db, db:
            db.execute("UPDATE provider_receipts SET attempt=?", ("f"*64,))
        self.assertEqual(self.digest(), before[-2])
        with self.assertRaisesRegex(ValueError, "RECOVERY_RECEIPT_MISMATCH"):
            self.recover()
        self.assert_blocked(before)

    def test_invalid_proof_and_precommit_failure_rollback_all_authority_updates(self):
        self.aborted()
        before, gate_before = self.journal().state(), self.transport().snapshot()
        with self.assertRaisesRegex(ValueError, "RECOVERY_UNAUTHENTICATED"):
            self.recover(verify=lambda *_: False)
        def fail():
            for path in (self.provider, self.authority):
                with closing(sqlite3.connect(path, timeout=0)) as db:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        db.execute("BEGIN IMMEDIATE")
            raise RuntimeError("precommit failure")
        with self.assertRaisesRegex(RuntimeError, "precommit failure"):
            self.recover(before_commit=fail)
        self.assert_blocked(before)
        self.assertEqual(self.transport().snapshot(), gate_before)
        with closing(sqlite3.connect(self.authority)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolutions").fetchone(), (0,))
