"""Independent authority history component tests; no runtime activation."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from alphora._authority_finalized_intents import (
    _DDL, _append_finalized_intent_locked, _genesis_checkpoint,
    _read_finalized_intents_locked,
)

_SCOPE = ("portfolio", "authority", "epoch")
_GENESIS = "0" * 64
_FIRST = "1" * 64
_SECOND = "2" * 64
_THIRD = "3" * 64


def _intent(revision, prior, op, start, end):
    return (*_SCOPE, revision, prior, op, "ACCOUNTING_SETTLEMENT", "a" * 64,
            "loss", "b" * 64, "c" * 64, "d" * 64, start, end)


class AuthorityFinalizedIntentTests(unittest.TestCase):
    def test_cold_history_and_valid_stale_prefix(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "authority.db"
                pin0 = _genesis_checkpoint(_SCOPE, _GENESIS)

                def read(db, pin, loss="loss"):
                    return _read_finalized_intents_locked(
                        db, scope=_SCOPE, genesis=_GENESIS,
                        trusted_loss=loss, trusted_checkpoint=pin)

                def append(db, pin, intent, successor):
                    return _append_finalized_intent_locked(
                        db, scope=_SCOPE, genesis=_GENESIS, trusted_loss="loss",
                        trusted_checkpoint=pin, trusted_pending_intent=intent,
                        trusted_successor=successor)

                first = _intent(0, _GENESIS, "first", 0, 1)
                second = _intent(1, _FIRST, "second", 1, 2)
                with closing(sqlite3.connect(path)) as db:
                    db.execute("PRAGMA journal_mode=" + mode)
                    db.execute(_DDL)
                    db.execute("BEGIN IMMEDIATE")
                    pin1 = append(db, pin0, first, _FIRST)
                    db.commit()

                with closing(sqlite3.connect(path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(read(db, pin1), ((first, _FIRST),))
                    pin2 = append(db, pin1, second, _SECOND)
                    db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(read(db, pin1), ((first, _FIRST),))
                    with self.assertRaises(ValueError):
                        read(db, pin2)
                    self.assertEqual(append(db, pin1, second, _SECOND), pin2)
                    db.commit()

                with closing(sqlite3.connect(path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    expected = ((first, _FIRST), (second, _SECOND))
                    self.assertEqual(read(db, pin2), expected)
                    with self.assertRaises(ValueError):
                        read(db, pin2, loss="forged")
                    with self.assertRaises(ValueError):
                        append(db, pin2, _intent(2, _SECOND, "first", 2, 3), _THIRD)
                    # A correct, previously trusted prefix does not authorize
                    # recovery against the newer independent checkpoint.
                    db.execute("DELETE FROM authority_finalized_intents_v1 WHERE successor=2")
                    self.assertEqual(read(db, pin1), expected[:1])
                    with self.assertRaises(ValueError):
                        read(db, pin2)
                    db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(read(db, pin2), expected)
