"""Inert synthetic-label prediction controls for research issue #77.

This is NOT a trading backtest, model deployment, or evidence of market
predictability. Labels are supplied synthetic integer basis points, not
computed or authenticated prices. No feature, holdout outcome, network,
broker, or runtime execution dependency is accepted here.
"""
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from hashlib import sha256
import json
import re

from .walk_forward import rolling_purged_folds, summarize_walk_forward_coverage

_MAX_SESSIONS = 5000
_MAX_ABS_LABEL_BPS = 1_000_000
_HASH = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class SyntheticBaselineInput:
    sessions: tuple[date, ...]
    preholdout_labels_bps: tuple[int, ...]
    train_sessions: int
    test_sessions: int
    label_horizon_sessions: int
    embargo_sessions: int
    holdout_sessions: int


@dataclass(frozen=True)
class FoldPredictionControl:
    ordinal: int
    test_start: int
    test_stop: int
    train_mean_bps: Fraction
    zero_mse_bps_squared: Fraction
    train_mean_mse_bps_squared: Fraction


@dataclass(frozen=True)
class SyntheticBaselineReceipt:
    input_sha256: str
    walk_forward_sha256: str
    output_sha256: str
    folds: tuple[FoldPredictionControl, ...]
    scope: str = "SYNTHETIC_PREDICTION_ONLY_CALLER_ATTESTED"


def _canonical_hash(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True).encode("ascii")).hexdigest()


def _prepare(spec):
    if (type(spec) is not SyntheticBaselineInput
            or type(spec.sessions) is not tuple
            or not 1 <= len(spec.sessions) <= _MAX_SESSIONS
            or type(spec.preholdout_labels_bps) is not tuple
            or len(spec.preholdout_labels_bps) > _MAX_SESSIONS
            or type(spec.holdout_sessions) is not int
            or spec.holdout_sessions < 1
            or any(type(x) is not int or abs(x) > _MAX_ABS_LABEL_BPS
                   for x in spec.preholdout_labels_bps)):
        raise ValueError("INVALID_SYNTHETIC_BASELINE_INPUT")
    options = dict(train_sessions=spec.train_sessions,
                   test_sessions=spec.test_sessions,
                   label_horizon_sessions=spec.label_horizon_sessions,
                   embargo_sessions=spec.embargo_sessions,
                   holdout_sessions=spec.holdout_sessions)
    coverage = summarize_walk_forward_coverage(spec.sessions, **options)
    folds = rolling_purged_folds(spec.sessions, **options)
    # No label is accepted if its maturity falls within the reserved holdout,
    # even when that label would not be used by any emitted fold.
    if len(spec.preholdout_labels_bps) != (
            coverage.holdout_start_index - spec.label_horizon_sessions):
        raise ValueError("INVALID_PREHOLDOUT_LABEL_COVERAGE")
    digest = _canonical_hash({
        "schema": "alphora-synthetic-label-controls-v1",
        "fold_input_sha256": coverage.input_fingerprint_sha256,
        "labels_bps": spec.preholdout_labels_bps,
        "controls": ["zero", "train_mean"],
        "metric": "exact_mse_bps_squared",
    })
    return digest, coverage.input_fingerprint_sha256, folds


def synthetic_input_sha256(spec: SyntheticBaselineInput) -> str:
    """Prepare a local input pin; persist it independently for a later replay."""
    return _prepare(spec)[0]


def evaluate_synthetic_baselines(
    spec: SyntheticBaselineInput, *, expected_input_sha256: str,
) -> SyntheticBaselineReceipt:
    """Score fixed zero and training-label mean controls on pre-holdout OOS.

    Exact rational arithmetic avoids floating point and random seed drift.
    Later folds may intentionally learn from earlier matured labels using the
    existing purged splitter. No fitting/selection on current test labels.
    Identical receipt hashes do not prove independent execution or data truth.
    """
    if (type(expected_input_sha256) is not str
            or _HASH.fullmatch(expected_input_sha256) is None):
        raise ValueError("SYNTHETIC_BASELINE_PIN_REQUIRED")
    digest, fold_digest, folds = _prepare(spec)
    if digest != expected_input_sha256:
        raise ValueError("SYNTHETIC_BASELINE_PIN_MISMATCH")
    labels = spec.preholdout_labels_bps
    results = []
    for fold in folds:
        train = labels[fold.train_start:fold.train_stop]
        test = labels[fold.test_start:fold.test_stop]
        mean = Fraction(sum(train), len(train))
        results.append(FoldPredictionControl(
            fold.ordinal, fold.test_start, fold.test_stop, mean,
            Fraction(sum(x*x for x in test), len(test)),
            sum((Fraction(x) - mean)**2 for x in test) / len(test),
        ))
    def pair(value):
        return [value.numerator, value.denominator]
    output = _canonical_hash({
        "schema": "alphora-synthetic-label-control-output-v1",
        "input_sha256": digest,
        "folds": [[x.ordinal, x.test_start, x.test_stop,
                   pair(x.train_mean_bps), pair(x.zero_mse_bps_squared),
                   pair(x.train_mean_mse_bps_squared)] for x in results],
    })
    return SyntheticBaselineReceipt(digest, fold_digest, output, tuple(results))
