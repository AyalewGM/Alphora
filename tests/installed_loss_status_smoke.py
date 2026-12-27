"""Explicit hosted Linux fixed-root smoke; not discovered by default.

Requires a fresh, separately provisioned /var/lib/alphora/loss-recovery-v1
owned by the unprivileged test user. Only synthetic fixture data is written.
Run with the non-editable installed interpreter from outside the checkout.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

from alphora import _installed_loss_status as installed
from test_pinned_local_settlement import PinnedFirstSettlementTests

ROOT = Path("/var/lib/alphora/loss-recovery-v1")


class InstalledFixedRootSmoke(PinnedFirstSettlementTests):
    def _owner_loss_recovery(self, registry, authority, recovery, pending, final=None):
        self.assertEqual(installed._configured_root(), ROOT)
        self.assertEqual(list(ROOT.iterdir()), [])
        store = Path(recovery["expected_row"][6])
        manifest = ROOT / "recovery.json"
        digest = ROOT / "recovery.sha256"

        def pin(path):
            info = path.stat()
            return [str(path), info.st_dev, info.st_ino]

        def snapshot():
            result = []
            for path in (registry, authority, store):
                with closing(sqlite3.connect(path)) as db:
                    result.append(tuple(db.iterdump()))
            return tuple(result)

        def observe(status, *args):
            before = snapshot()
            completed = subprocess.run(
                [sys.executable, "-I", "-m", "alphora._installed_loss_status", *args],
                cwd="/", text=True, capture_output=True, timeout=30)
            verified = status != "UNVERIFIED"
            self.assertEqual(completed.returncode, 0 if verified else 2,
                             completed.stderr)
            self.assertEqual(json.loads(completed.stdout), dict(
                scope="offline-first-settlement-loss-v1", status=status,
                loss_verified=verified, new_admission_allowed=False,
                retry_allowed=False))
            self.assertEqual(snapshot(), before)

        doc = dict(fixture="offline-first-settlement-loss-v1",
                   registry=pin(registry), authority=pin(authority),
                   row=list(recovery["expected_row"]), successor=recovery["expected"],
                   request=recovery["trusted_request_digest"],
                   loss=recovery["required_loss"])
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")
        correct = sha256(raw).hexdigest().encode("ascii") + b"\n"
        status = ("QUARANTINED_PREDECESSOR" if final is None
                  else "COMMITTED_SUCCESSOR_PENDING")
        try:
            observe("UNVERIFIED")
            manifest.write_bytes(raw)
            digest.write_bytes(correct)
            observe(status)
            observe(status)  # independent cold interpreter
            observe("UNVERIFIED", "/untrusted/root")
            digest.write_bytes(b"0" * 64 + b"\n")
            observe("UNVERIFIED")
            digest.write_bytes(correct)
            manifest.write_bytes(raw + b" ")
            observe("UNVERIFIED")
            manifest.write_bytes(raw)
            # Existing synthetic recovery fixture performs finalization only
            # if a successor already committed, and checks the financial dump.
            super()._owner_loss_recovery(registry, authority, recovery, pending, final)
            observe(status if final is None else "FINALIZED_SUCCESSOR")
        finally:
            manifest.unlink(missing_ok=True)
            digest.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.platform != "linux" or os.geteuid() == 0:
        raise SystemExit("requires isolated unprivileged Linux test owner")
    if not Path(installed.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit("requires non-editable installed package")
    if installed._configured_root() != ROOT or list(ROOT.iterdir()):
        raise SystemExit("requires freshly provisioned empty fixed trust root")
    os.umask(0o077)
    suite = unittest.TestSuite(InstalledFixedRootSmoke(name) for name in (
        "test_incurred_loss_before_consumption_quarantines",
        "test_incurred_committed_successor_finalizes_with_sticky_loss"))
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
