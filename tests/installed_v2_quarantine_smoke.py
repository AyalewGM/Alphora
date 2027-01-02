"""Hosted, non-editable installed V2 status smoke. Synthetic data only.

A marker-free observation must match the independently retained predecessor.
No operational admission or recovery is exercised.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from alphora import _installed_v2_quarantine_status as installed
from test_installed_v2_quarantine_status import InstalledV2QuarantineStatusTests

ROOT = Path("/var/lib/alphora/v2-quarantine-v1")


class InstalledV2FixedRootSmoke(InstalledV2QuarantineStatusTests):
    def test_installed_cli_root_and_corrupt_predecessor(self):
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                _root, registry, authority, doc, previous = self._fixture(Path(tmp).resolve(), journal)
                financial = Path(doc["financial"][0])
                current = financial.read_bytes()

                def snapshot():
                    result = []
                    for path in (registry, authority):
                        with closing(sqlite3.connect(path)) as db:
                            result.append(tuple(db.iterdump()))
                    return tuple(result), financial.read_bytes()

                def observe(expected, *args):
                    before = snapshot()
                    completed = subprocess.run(
                        [sys.executable, "-I", "-m",
                         "alphora._installed_v2_quarantine_status", *args],
                        cwd="/", text=True, capture_output=True, timeout=30)
                    self.assertEqual(completed.returncode,
                                     2 if expected == "UNVERIFIED" else 0,
                                     completed.stderr)
                    self.assertEqual(json.loads(completed.stdout), dict(
                        scope="offline-v2-cold-quarantine-v1", status=expected,
                        new_admission_allowed=False, retry_allowed=False,
                        rollover_allowed=False))
                    self.assertEqual(snapshot(), before)
                    # SQLite read-only WAL connections may create sidecars;
                    # record their presence, not a claim of zero FS writes.
                    print(journal, expected, "sidecars:",
                          [p.name for p in registry.parent.iterdir()
                           if p.name.endswith(("-wal", "-shm"))])

                try:
                    self.assertEqual(list(ROOT.iterdir()), [])
                    observe("UNVERIFIED")
                    self._write_pin(ROOT, doc)
                    observe("NO_UNRESOLVED_MARKER_OBSERVED")
                    observe("UNVERIFIED", "/untrusted/root")
                    ROOT.chmod(0o755)
                    observe("UNVERIFIED")
                    ROOT.chmod(0o700)
                    (ROOT / "quarantine.sha256").write_text("0" * 64 + "\n",
                                                            encoding="ascii")
                    observe("UNVERIFIED")
                    self._write_pin(ROOT, doc)
                    before_pin = financial.stat()
                    financial.write_bytes(previous)
                    self.assertEqual((financial.stat().st_dev, financial.stat().st_ino),
                                     (before_pin.st_dev, before_pin.st_ino))
                    with closing(sqlite3.connect(financial)) as db:
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    observe("UNVERIFIED")
                    financial.write_bytes(current)
                    observe("NO_UNRESOLVED_MARKER_OBSERVED")
                    financial.write_bytes(b"not a SQLite database" * 128)
                    self.assertEqual((financial.stat().st_dev, financial.stat().st_ino),
                                     (before_pin.st_dev, before_pin.st_ino))
                    with closing(sqlite3.connect(financial)) as db:
                        with self.assertRaises(sqlite3.DatabaseError):
                            db.execute("SELECT name FROM sqlite_master").fetchall()
                    # Same inode does not authenticate content. Positive
                    # PENDING/LOSS markers remain visible after this failure.
                    observe("UNVERIFIED")
                    self._sql(registry, "UPDATE veto_registry_v3 SET operation=?",
                              ("v2-observation-" + "b" * 64,))
                    observe("REGISTRY_PENDING_QUARANTINE")
                    self._sql(authority, "UPDATE veto_prepare_v2 SET "
                              "generation=1,state='PENDING',token='loss'")
                    observe("AUTHORITY_PENDING_QUARANTINE")
                    self._sql(registry, "UPDATE veto_registry_v3 SET veto='loss'")
                    observe("REGISTRY_VETO_OBSERVED")
                finally:
                    ROOT.chmod(0o700)
                    (ROOT / "quarantine.json").unlink(missing_ok=True)
                    (ROOT / "quarantine.sha256").unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.platform != "linux" or os.geteuid() == 0:
        raise SystemExit("requires isolated unprivileged Linux test owner")
    if not Path(installed.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit("requires non-editable installed package")
    if installed._configured_root() != ROOT or list(ROOT.iterdir()):
        raise SystemExit("requires freshly provisioned empty fixed trust root")
    os.umask(0o077)
    suite = unittest.TestSuite([InstalledV2FixedRootSmoke(
        "test_installed_cli_root_and_corrupt_predecessor")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
