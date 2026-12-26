"""Independent authority history component tests; no runtime activation."""
from contextlib import closing
from pathlib import Path
import json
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


    def test_mixed_class_history_preserves_loss_and_independent_classification(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "authority.db"
                pin0 = _genesis_checkpoint(_SCOPE, _GENESIS)

                def read(db, pin, loss):
                    return _read_finalized_intents_locked(
                        db, scope=_SCOPE, genesis=_GENESIS,
                        trusted_loss=loss, trusted_checkpoint=pin)

                def append(db, pin, intent, successor, loss):
                    return _append_finalized_intent_locked(
                        db, scope=_SCOPE, genesis=_GENESIS,
                        trusted_loss=loss, trusted_checkpoint=pin,
                        trusted_pending_intent=intent,
                        trusted_successor=successor)

                def admission(revision, prior, operation):
                    return (*_SCOPE, revision, prior, operation,
                            "ADMISSION", "a" * 64, *((None,) * 6))

                first = admission(0, _GENESIS, "admit")
                settlement = _intent(1, _FIRST, "settle", 0, 1)
                with closing(sqlite3.connect(path)) as db:
                    db.execute("PRAGMA journal_mode=" + mode)
                    db.execute(_DDL)
                    db.execute("BEGIN IMMEDIATE")
                    # Standalone LOSS must veto fresh admission even when
                    # no financial intent has ever been finalized.
                    before = db.total_changes
                    with self.assertRaises(ValueError):
                        append(db, pin0, first, _FIRST, "loss")
                    self.assertEqual(db.total_changes, before)
                    self.assertEqual(read(db, pin0, "loss"), ())
                    # A separate synthetic CLEAR fixture: the supplied pin
                    # is not an operational mechanism for clearing LOSS.
                    db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    pin1 = append(db, pin0, first, _FIRST, None)
                    db.commit()

                with closing(sqlite3.connect(path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    # The original admission remains valid historical
                    # evidence after LOSS, but no new admission is allowed.
                    self.assertEqual(read(db, pin1, "loss"), ((first, _FIRST),))
                    before = db.total_changes
                    with self.assertRaises(ValueError):
                        append(db, pin1, admission(1, _FIRST, "late"),
                               _SECOND, "loss")
                    self.assertEqual(db.total_changes, before)
                    pin2 = append(db, pin1, settlement, _SECOND, "loss")
                    db.commit()

                expected = ((first, _FIRST), (settlement, _SECOND))
                with closing(sqlite3.connect(path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(read(db, pin2, "loss"), expected)
                    self.assertRaises(ValueError, read, db, pin2, None)
                    db.rollback()
                    # Both alternate histories are structurally valid
                    # without the independent checkpoint. Keep that pin
                    # unchanged while forging classification or request.
                    forged_class = admission(1, _FIRST, "settle")
                    forged_request = (*settlement[:7], "e" * 64, *settlement[8:])
                    for forged in (forged_class, forged_request):
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            "UPDATE authority_finalized_intents_v1 SET evidence=? "
                            "WHERE successor=2",
                            (json.dumps((forged, _SECOND), ensure_ascii=True,
                                        separators=(",", ":")),))
                        with self.assertRaises(ValueError):
                            read(db, pin2, "loss")
                        db.rollback()
                        db.execute("BEGIN IMMEDIATE")
                        self.assertEqual(read(db, pin2, "loss"), expected)
                        db.rollback()
