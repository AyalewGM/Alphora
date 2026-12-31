"""Cold installed quarantine status is not admission or recovery authority."""
from contextlib import closing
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


class InstalledV2QuarantineStatusTests(unittest.TestCase):
    def _fixture(self, tmp, journal):
        root = tmp / "owner"
        root.mkdir(mode=0o700)
        stores = tmp / "stores"
        stores.mkdir()
        registry, authority, financial = (stores / name for name in
                                          ("registry.db", "authority.db", "financial.db"))
        financial.touch()

        def pin(path):
            info = path.stat()
            return [str(path), info.st_dev, info.st_ino]

        with closing(sqlite3.connect(registry)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_OPERATION_DDL)
            db.execute(_TERMINAL_DDL)
            db.execute("INSERT INTO veto_registry_v3 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, "portfolio", "authority", str(authority), "epoch",
                        None, *pin(financial), 0, "a" * 64, None, None, 0))
            db.commit()
        with closing(sqlite3.connect(authority)) as db:
            db.execute("PRAGMA journal_mode=" + journal)
            db.execute(_REGISTERED_DDL)
            db.execute("INSERT INTO veto_prepare_v2 VALUES (?,?,?,?,?,?)",
                       (1, "portfolio", "authority", 0, "CLEAR", None))
            db.commit()
        doc = dict(domain="offline-v2-cold-quarantine-v1",
                   identity=["portfolio", "authority", "epoch"],
                   registry=pin(registry), authority=pin(authority),
                   financial=pin(financial), revision=0, commitment="a" * 64)
        self._write_pin(root, doc)
        return root, registry, authority, doc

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
                root, registry, authority, _ = self._fixture(Path(tmp).resolve(), journal)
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
                root, registry, authority, doc = self._fixture(Path(tmp).resolve(), journal)
                (root / "quarantine.sha256").write_text("0" * 64 + "\n", encoding="ascii")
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
