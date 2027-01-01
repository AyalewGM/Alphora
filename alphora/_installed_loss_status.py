"""Bounded installed OFFLINE LOSS status entry point (Linux canonical-root scope).

Run explicitly with the trusted installed interpreter:
    python -I -m alphora._installed_loss_status

The OS owner must provision /var/lib/alphora/loss-recovery-v1 privately,
outside the candidate-store backup set, with independently retained
recovery.json and recovery.sha256. No directory or pin is created here.
No command-line, environment, cwd, or request-selected trust root.
Platforms with symlinked /var (including typical macOS) fail closed;
no platform-specific alternate root has been provisioned or accepted.
This is historical containment evidence, not a financial balance or a
trading permission. No finalization, posting, retry, or rollover.
The trusted OS owner must maintain stable paths and separately retain
the evidence; hostile owner and trust-root rollback are out of scope.
"""
import json
import os
from pathlib import Path
import stat
import sys

from ._owner_loss_settlement_recovery import classify_owner_pinned_loss_settlement

_FIXED_ROOT = Path("/var/lib/alphora/loss-recovery-v1")
_VERIFIED = frozenset(("QUARANTINED_PREDECESSOR", "COMMITTED_SUCCESSOR_PENDING",
                       "FINALIZED_SUCCESSOR"))
_ERROR = "INSTALLED_LOSS_STATUS_UNVERIFIED"


def _configured_root():
    # Reject symlinks, non-directories and directories writable by unrelated
    # users at every component. The final private directory belongs to
    # the service owner; ancestors may also belong to the system owner.
    uid = os.geteuid()
    for path in (*reversed(_FIXED_ROOT.parents), _FIXED_ROOT):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid)
                or info.st_mode & 0o022):
            raise ValueError(_ERROR)
        if path == _FIXED_ROOT and (info.st_uid != uid or info.st_mode & 0o077):
            raise ValueError(_ERROR)
    return _FIXED_ROOT


def _report(status, *, verified):
    return dict(scope="offline-first-settlement-loss-v1", status=status,
                loss_verified=verified, new_admission_allowed=False,
                retry_allowed=False)


def read_installed_loss_status():
    """Return only a bounded status; never return raw registry or pin data."""
    status, _row = classify_owner_pinned_loss_settlement(
        trust_root=_configured_root())
    if status not in _VERIFIED:
        raise ValueError(_ERROR)
    return _report(status, verified=True)


def main():
    # This explicit process entry point never accepts path or evidence
    # arguments. An unavailable or malformed observation is not CLEAR.
    try:
        if len(sys.argv) != 1:
            raise ValueError(_ERROR)
        report = read_installed_loss_status()
    except Exception:
        print(json.dumps(_report("UNVERIFIED", verified=False), sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
