"""Cold installed quarantine status is not admission or recovery authority."""
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from alphora import _installed_v2_quarantine_status as status
from alphora._financial_operation_registry import _OPERATION_DDL, _TERMINAL_DDL
from alphora._independent_veto_prepare import _REGISTERED_DDL
from alphora._financial_genesis import _create_financial_store
from alphora._financial_preflight import _catalog, _financial_state_commitment_locked
from alphora._receipt_persistence_v2 import (
    _RECEIPT_V2_DDL, _append_v2_observation_locked, _v2_content_and_economics_locked,
)
from alphora._receipt_transition_v2 import _ReceiptV2, _request_digest_v2
from alphora.broker._local_venue_config import _LocalVenueConfig
from alphora.session_equity import SessionEquityCheckpoint


class InstalledV2QuarantineStatusTests(unittest.TestCase):
    def _fixture(self, tmp, journal):
        root = tmp / "owner"
        root.mkdir(mode=0o700)
        stores = tmp / "stores"
        stores.mkdir()
        registry, authority, financial = (stores / name for name in
                                          ("registry.db", "authority.db", "financial.db"))
        session = "2026-12-16"
        _create_financial_store(financial, session_id=session,
                                venue_config=_LocalVenueConfig("fixture-venue", D(100000), D(0), D(1)),
                                checkpoint_opening_receipt="a" * 64)
        with closing(sqlite3.connect(financial, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(_RECEIPT_V2_DDL)
            db.execute("BEGIN")
            catalog = _catalog(db)
            predecessor = _financial_state_commitment_locked(db, catalog)
            db.rollback()
        # Both snapshots are valid, closed SQLite files from the same fixture.
        previous = financial.read_bytes()
        with closing(sqlite3.connect(financial, isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            prior, economics = _v2_content_and_economics_locked(db, catalog)
            SessionEquityCheckpoint(db)._observe_in_transaction(
                session_id=session, equity=D("105000"), receipt="b" * 64,
                expected_revision=0, reconciled=True, marks_verified=True)
            content, economic_after = _v2_content_and_economics_locked(db, catalog)
            candidate = _ReceiptV2(("portfolio", "authority", "epoch", session),
                                   0, 0, 1, "observe-mark", "mark-1", "0" * 64,
                                   prior, content, economics, economic_after)
            candidate = replace(candidate, request_digest=_request_digest_v2(candidate))
            _append_v2_observation_locked(
                db, catalog, candidate=candidate, pinned_history=(),
                pinned_content=prior, pinned_economics=economics)
            commitment = _financial_state_commitment_locked(db, catalog)
            db.commit()
        # Synthetic owner pin, retained outside the candidate databases.
        catalog_pin = sha256(json.dumps(catalog, ensure_ascii=True, separators=(",", ":"),
                                        allow_nan=False).encode("ascii")).hexdigest()

        def pin(path):
            info = path.stat()
            return [str(path), info.st_dev, info.st_ino]

        with closing(sqlite3.connect(registry)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_OPERATION_DDL)
            db.execute(_TERMINAL_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch",
                        None, *pin(financial), 1, commitment, None, None, 0))
            db.execute("INSERT INTO veto_registry_v3_terminal VALUES (?,?,?,?)",
                       (1, "v2-observation-" + "e" * 64, predecessor, commitment))
            db.commit()
        with closing(sqlite3.connect(authority)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_REGISTERED_DDL)
            db.execute("INSERT INTO veto_prepare_v2 VALUES (?,?,?,?,?,?)",
                       (1, "portfolio", "authority", 0, "CLEAR", None))
            db.commit()
        doc = dict(domain="offline-v2-cold-quarantine-v2",
                   identity=["portfolio", "authority", "epoch"],
                   registry=pin(registry), authority=pin(authority),
                   financial=pin(financial), revision=1, commitment=commitment,
                   catalog=catalog_pin)
        self._write_pin(root, doc)
        return root, registry, authority, doc, previous

    def _write_pin(self, root, doc):
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
        (root / "quarantine.json").write_bytes(raw)
        (root / "quarantine.sha256").write_text(sha256(raw).hexdigest() + "\n",
                                                encoding="ascii")

    def _read(self, root, expected):
        with patch.object(status, "_configured_root", return_value=root):
            actual = status.read_installed_v2_quarantine_status()
        self.assertEqual(actual, status._report(expected))
        self.assertFalse(actual["new_admission_allowed"])
        self.assertFalse(actual["retry_allowed"])
        self.assertFalse(actual["rollover_allowed"])

    def _sql(self, path, statement, args=()):
        with closing(sqlite3.connect(path)) as db:
            db.execute(statement, args)
            db.commit()

    def test_clear_pending_and_latched_states_never_authorize(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root, registry, authority, _, _ = self._fixture(Path(tmp).resolve(), journal)
                self._read(root, "NO_UNRESOLVED_MARKER_OBSERVED")
                token = "v2-observation-" + "b" * 64
                self._sql(registry, "UPDATE veto_registry_v3 SET operation=?", (token,))
                self._read(root, "REGISTRY_PENDING_QUARANTINE")
                self._sql(registry, "UPDATE veto_registry_v3 SET expected=?,commit_started=1",
                          ("c" * 64,))
                self._read(root, "REGISTRY_PENDING_QUARANTINE")
                self._sql(authority, "UPDATE veto_prepare_v2 SET generation=1,state='PENDING',token='loss'")
                self._read(root, "AUTHORITY_PENDING_QUARANTINE")
                self._sql(registry, "UPDATE veto_registry_v3 SET veto='loss'")
                self._read(root, "REGISTRY_VETO_OBSERVED")
                with closing(sqlite3.connect(registry)) as db:
                    self.assertEqual(db.execute("SELECT operation,expected,commit_started,veto "
                                                "FROM veto_registry_v3").fetchone(),
                                     (token, "c" * 64, 1, "loss"))
                with closing(sqlite3.connect(authority)) as db:
                    self.assertEqual(db.execute("SELECT generation,state,token FROM veto_prepare_v2").fetchone(),
                                     (1, "PENDING", "loss"))

    def test_unverified_pin_schema_or_store_never_authorizes(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root, registry, authority, doc, _ = self._fixture(Path(tmp).resolve(), journal)
                (root / "quarantine.sha256").write_text("0" * 64 + "\n", encoding="ascii")
                self._read(root, "UNVERIFIED")
                self._write_pin(root, dict(doc, catalog="d" * 64))
                self._read(root, "UNVERIFIED")
                self._write_pin(root, dict(doc, commitment="d" * 64))
                self._read(root, "UNVERIFIED")
                self._write_pin(root, doc)
                self._sql(registry, "UPDATE veto_registry_v3 SET veto='loss'")
                self._read(root, "UNVERIFIED")  # authority still CLEAR
                self._sql(registry, "UPDATE veto_registry_v3 SET veto=NULL")
                self._sql(registry, "DROP TABLE veto_registry_v3_terminal")
                self._read(root, "UNVERIFIED")
                authority.unlink()
                self._read(root, "UNVERIFIED")
                self.assertFalse(authority.exists())

    def test_valid_prior_same_inode_restore_is_not_current_predecessor(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root, registry, authority, doc, previous = self._fixture(Path(tmp).resolve(), journal)
                financial = Path(doc["financial"][0])
                current = financial.read_bytes()
                self._read(root, "NO_UNRESOLVED_MARKER_OBSERVED")
                financial.write_bytes(previous)
                self.assertEqual((financial.stat().st_dev, financial.stat().st_ino),
                                 tuple(doc["financial"][1:]))
                with closing(sqlite3.connect(financial)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(SessionEquityCheckpoint(db).snapshot().last_equity, D(100000))
                self._read(root, "UNVERIFIED")
                financial.write_bytes(current)
                self._read(root, "NO_UNRESOLVED_MARKER_OBSERVED")
                financial.write_bytes(b"not SQLite")
                self._read(root, "UNVERIFIED")
                self._sql(registry, "UPDATE veto_registry_v3 SET operation=?",
                          ("v2-observation-" + "b" * 64,))
                self._read(root, "REGISTRY_PENDING_QUARANTINE")
                self._sql(authority, "UPDATE veto_prepare_v2 SET generation=1,state='PENDING',token='loss'")
                self._sql(registry, "UPDATE veto_registry_v3 SET veto='loss'")
                self._read(root, "REGISTRY_VETO_OBSERVED")
