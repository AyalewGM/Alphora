"""Pinned synthetic-control run envelope, not a full experiment manifest.

All checkout identifiers and environment evidence are caller-supplied.
No Git, filesystem, vendor, broker, runtime or network access is performed.
A matching receipt demonstrates deterministic local binding, not independent
execution, authenticated provenance, market performance or release readiness.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .synthetic_baseline import (
    SyntheticBaselineInput, SyntheticBaselineReceipt, evaluate_synthetic_baselines,
)

_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_ENV_BYTES = 1_048_576


@dataclass(frozen=True)
class SyntheticRunPlan:
    source_commit: str
    source_tree: str
    environment_sha256: str
    baseline_input_sha256: str


@dataclass(frozen=True)
class SyntheticRunReceipt:
    plan_sha256: str
    baseline: SyntheticBaselineReceipt
    run_sha256: str
    scope: str = "SYNTHETIC_RUN_CALLER_ATTESTED"


def _valid_digest(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _hash(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True).encode("ascii")).hexdigest()


def environment_sha256(evidence: bytes) -> str:
    """Hash exact nonempty, bounded offline environment evidence bytes."""
    if type(evidence) is not bytes or not 1 <= len(evidence) <= _MAX_ENV_BYTES:
        raise ValueError("INVALID_ENVIRONMENT_EVIDENCE")
    return sha256(evidence).hexdigest()


def synthetic_plan_sha256(plan: SyntheticRunPlan) -> str:
    """Calculate a plan pin to retain separately BEFORE executing the plan."""
    if (type(plan) is not SyntheticRunPlan
            or not _valid_digest(plan.source_commit, _GIT_SHA)
            or not _valid_digest(plan.source_tree, _GIT_SHA)
            or not _valid_digest(plan.environment_sha256, _SHA256)
            or not _valid_digest(plan.baseline_input_sha256, _SHA256)):
        raise ValueError("INVALID_SYNTHETIC_RUN_PLAN")
    return _hash({
        "schema": "alphora-synthetic-run-plan-v1",
        "source_commit": plan.source_commit,
        "source_tree": plan.source_tree,
        "environment_sha256": plan.environment_sha256,
        "baseline_input_sha256": plan.baseline_input_sha256,
        "scope": "SYNTHETIC_RUN_CALLER_ATTESTED",
    })


def run_pinned_synthetic_controls(
    plan: SyntheticRunPlan, spec: SyntheticBaselineInput, *,
    expected_plan_sha256: str, observed_source_commit: str,
    observed_source_tree: str, environment_evidence: bytes,
) -> SyntheticRunReceipt:
    """Check a separately retained plan, then actually evaluate the controls.

    The caller must obtain checkout IDs and environment bytes from a trusted
    clean runner. This function only compares them, never authenticates them.
    It does not accept an already constructed output receipt from the caller.
    """
    if not _valid_digest(expected_plan_sha256, _SHA256):
        raise ValueError("SYNTHETIC_RUN_PLAN_PIN_REQUIRED")
    pin = synthetic_plan_sha256(plan)
    if pin != expected_plan_sha256:
        raise ValueError("SYNTHETIC_RUN_PLAN_PIN_MISMATCH")
    if (not _valid_digest(observed_source_commit, _GIT_SHA)
            or not _valid_digest(observed_source_tree, _GIT_SHA)
            or observed_source_commit != plan.source_commit
            or observed_source_tree != plan.source_tree):
        raise ValueError("SYNTHETIC_RUN_CHECKOUT_MISMATCH")
    if environment_sha256(environment_evidence) != plan.environment_sha256:
        raise ValueError("SYNTHETIC_RUN_ENVIRONMENT_MISMATCH")
    baseline = evaluate_synthetic_baselines(
        spec, expected_input_sha256=plan.baseline_input_sha256)
    digest = _hash({
        "schema": "alphora-synthetic-run-result-v1",
        "plan_sha256": pin,
        "baseline_input_sha256": baseline.input_sha256,
        "walk_forward_sha256": baseline.walk_forward_sha256,
        "output_sha256": baseline.output_sha256,
        "baseline_scope": baseline.scope,
    })
    return SyntheticRunReceipt(pin, baseline, digest)
