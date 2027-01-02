"""Bounded local installed status boundary, without a provisioned OS root."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import stat
import unittest
from unittest.mock import patch

from alphora import _installed_loss_status as installed


class InstalledLossStatusTests(unittest.TestCase):
    def _invoke(self, args):
        out = io.StringIO()
        with patch.object(installed.sys, "argv", args), redirect_stdout(out):
            code = installed.main()
        return code, json.loads(out.getvalue())

    def test_fixed_root_requires_safe_owner_ancestry(self):
        root = Path("/var/lib/alphora/loss-recovery-v1")
        self.assertEqual(installed._FIXED_ROOT, root)
        seen = []

        def info(path):
            seen.append(path)
            return SimpleNamespace(st_uid=123 if path == root else 0,
                                   st_mode=stat.S_IFDIR | (0o700 if path == root else 0o755))

        with patch.object(installed.os, "geteuid", return_value=123), patch.object(Path, "lstat", info):
            self.assertEqual(installed._configured_root(), root)
        self.assertEqual(seen, [*reversed(root.parents), root])
        for bad in (stat.S_IFLNK | 0o777, stat.S_IFDIR | 0o777):
            def unsafe(path):
                result = info(path)
                if path == root.parent:
                    result.st_mode = bad
                return result
            with patch.object(installed.os, "geteuid", return_value=123), patch.object(Path, "lstat", unsafe):
                with self.assertRaises(ValueError):
                    installed._configured_root()

    def test_cli_refuses_supplied_root_without_observation(self):
        with patch.object(installed, "classify_owner_pinned_loss_settlement") as observe:
            code, report = self._invoke(["status", "/untrusted/root"])
            observe.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "UNVERIFIED")
        self.assertFalse(report["loss_verified"])
        self.assertFalse(report["new_admission_allowed"])
        self.assertFalse(report["retry_allowed"])

    def test_missing_root_and_unknown_result_fail_closed(self):
        with patch.object(installed, "_configured_root", side_effect=FileNotFoundError("private path")):
            code, report = self._invoke(["status"])
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "UNVERIFIED")
        self.assertNotIn("private path", str(report))
        with patch.object(installed, "_configured_root", return_value=installed._FIXED_ROOT), patch.object(
            installed, "classify_owner_pinned_loss_settlement", return_value=("CLEAR", ("secret",))
        ):
            code, report = self._invoke(["status"])
        self.assertEqual(code, 2)
        self.assertFalse(report["loss_verified"])

    def test_only_bounded_historical_status_exposed(self):
        for status in installed._VERIFIED:
            with self.subTest(status=status), patch.object(
                installed, "_configured_root", return_value=installed._FIXED_ROOT
            ), patch.object(installed, "classify_owner_pinned_loss_settlement",
                            return_value=(status, ("private pin",))) as observe:
                code, report = self._invoke(["status"])
                observe.assert_called_once_with(trust_root=installed._FIXED_ROOT)
            self.assertEqual(code, 0)
            self.assertEqual(report, dict(scope="offline-first-settlement-loss-v1",
                status=status, loss_verified=True, new_admission_allowed=False,
                retry_allowed=False))
