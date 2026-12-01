"""Replay the pinned synthetic controls in distinct Python interpreters.

This exercises same-checkout reproducibility, not independent source
authentication, a full dependency lock, or a market-data experiment.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


# The parent pins once; children receive the exact retained plan and input.
# Each child samples its own checkout identifiers and interpreter evidence.
_WORKER = r"""
from dataclasses import asdict
from datetime import date, timedelta
import json
import subprocess
import sys

from alphora.research.synthetic_baseline import (
    SyntheticBaselineInput, synthetic_input_sha256,
)
from alphora.research.synthetic_run import (
    SyntheticRunPlan, environment_sha256, synthetic_plan_sha256,
    run_pinned_synthetic_controls,
)

git = sys.argv[1]
commit, tree = subprocess.check_output(
    [git, "rev-parse", "HEAD", "HEAD^{tree}"],
    text=True, timeout=10,
).splitlines()
evidence = json.dumps(
    {"implementation": sys.implementation.name, "version": sys.version,
     "platform": sys.platform, "byteorder": sys.byteorder},
    sort_keys=True, separators=(",", ":"),
).encode("ascii")
spec = SyntheticBaselineInput(
    tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(12)),
    tuple(range(1, 9)), 3, 2, 1, 0, 3,
)
if sys.argv[2] == "pin":
    plan = SyntheticRunPlan(
        commit, tree, environment_sha256(evidence), synthetic_input_sha256(spec),
    )
    print(json.dumps({"plan": asdict(plan), "pin": synthetic_plan_sha256(plan)}))
else:
    retained = json.load(sys.stdin)
    result = run_pinned_synthetic_controls(
        SyntheticRunPlan(**retained["plan"]), spec,
        expected_plan_sha256=retained["pin"],
        observed_source_commit=commit, observed_source_tree=tree,
        environment_evidence=evidence,
    )
    print(json.dumps({
        "plan": result.plan_sha256, "run": result.run_sha256,
        "input": result.baseline.input_sha256,
        "fold": result.baseline.walk_forward_sha256,
        "output": result.baseline.output_sha256,
        "controls": [[str(f.train_mean_bps), str(f.zero_mse_bps_squared),
                      str(f.train_mean_mse_bps_squared)] for f in result.baseline.folds],
        "scope": result.scope,
    }, sort_keys=True))
"""


class SyntheticProcessReplayTests(unittest.TestCase):
    def test_pinned_receipt_replays_across_fresh_interpreters(self):
        root = Path(__file__).resolve().parents[1]
        git = shutil.which("git")
        if git is None or not (root / ".git").exists():
            self.skipTest("Git checkout required for sampled commit/tree identifiers")

        def worker(mode, seed, retained=""):
            # Do not pass arbitrary ambient application or broker configuration.
            env = {"PYTHONHASHSEED": str(seed)}
            if os.name == "nt" and "SYSTEMROOT" in os.environ:
                env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
            return subprocess.check_output(
                [sys.executable, "-B", "-S", "-c", _WORKER, git, mode],
                cwd=root, env=env, input=retained, text=True, timeout=30,
            )

        retained = worker("pin", 17)
        first = worker("replay", 29, retained)
        second = worker("replay", 43, retained)
        self.assertEqual(first, second)
        result = json.loads(first)
        plan = json.loads(retained)
        self.assertEqual(result["plan"], plan["pin"])
        self.assertEqual(result["input"], plan["plan"]["baseline_input_sha256"])
        self.assertEqual(result["scope"], "SYNTHETIC_RUN_CALLER_ATTESTED")
        self.assertEqual(result["controls"], [
            ["2", "61/2", "25/2"], ["4", "113/2", "25/2"],
        ])

    def test_pinned_receipt_replays_in_separate_clean_local_checkouts(self):
        """Independent local Git object stores, not independent vendor provenance."""
        root = Path(__file__).resolve().parents[1]
        git = shutil.which("git")
        if git is None or not (root / ".git").exists():
            self.skipTest("Git checkout required for clean local clones")
        # Clone only committed content over the local file transport, without
        # sharing objects, inheriting user Git configuration or network access.
        env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0"}
        if os.name == "nt" and "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

        def git_run(*args, cwd=root):
            return subprocess.check_output(
                [git, "-c", "protocol.allow=never", "-c",
                 "protocol.file.allow=always", *args],
                cwd=cwd, env=env, text=True, timeout=60,
                stderr=subprocess.PIPE,
            )

        expected = git_run("rev-parse", "HEAD", "HEAD^{tree}").splitlines()

        def worker(checkout, mode, seed, retained=""):
            worker_env = dict(env, PYTHONHASHSEED=str(seed))
            return subprocess.check_output(
                [sys.executable, "-B", "-S", "-c", _WORKER, git, mode],
                cwd=checkout, env=worker_env, input=retained,
                text=True, timeout=30,
            )

        with tempfile.TemporaryDirectory() as tmp:
            clones = [Path(tmp) / name for name in ("pin", "replay-a", "replay-b")]
            for checkout in clones:
                git_run("clone", "--no-local", "--no-hardlinks", "--no-tags",
                        "--depth=1", "--no-checkout", root.as_uri(), str(checkout))
                git_run("checkout", "--detach", expected[0], cwd=checkout)
                self.assertEqual(git_run("rev-parse", "HEAD", "HEAD^{tree}",
                                         cwd=checkout).splitlines(), expected)
                self.assertFalse((checkout / ".git/objects/info/alternates").exists())
                self.assertEqual(git_run("status", "--porcelain", "--untracked-files=all",
                                         cwd=checkout), "")
            retained = worker(clones[0], "pin", 17)
            first = worker(clones[1], "replay", 29, retained)
            second = worker(clones[2], "replay", 43, retained)
            self.assertEqual(first, second)
            result = json.loads(first)
            self.assertEqual(result["plan"], json.loads(retained)["pin"])
            self.assertEqual(result["scope"], "SYNTHETIC_RUN_CALLER_ATTESTED")
            self.assertEqual(result["controls"], [
                ["2", "61/2", "25/2"],
                ["4", "113/2", "25/2"],
            ])
            for checkout in clones:
                self.assertEqual(git_run("status", "--porcelain", "--untracked-files=all",
                                         cwd=checkout), "")
